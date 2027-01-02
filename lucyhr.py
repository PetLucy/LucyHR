#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 PetLucy

import sys
import os
import argparse
import asyncio
import time
import logging
import traceback
import json
import getpass
import threading
import socket
import ipaddress
import copy
import re
import signal
from collections import deque
from importlib.metadata import version as package_version, PackageNotFoundError
from datetime import datetime
from pathlib import Path
from logging.handlers import RotatingFileHandler


# -----------------------
# Qt / desktop environment bootstrap
# -----------------------
def prepare_qt_environment():
    """Make Qt startup resilient when LucyHR is launched by another GUI app or service.

    Launchers built with Qt (or packaged applications) can leak their own Qt plugin
    paths into child processes. Mixing those paths with PySide6's Qt installation can
    produce the classic "platform plugin was found but could not be loaded" error.
    Clean those inherited plugin-path overrides before importing PySide6.
    """
    notes = []

    for name in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        old = os.environ.pop(name, None)
        if old:
            notes.append(f"cleared inherited {name}={old}")

    if sys.platform.startswith("linux"):
        # Some automation launchers don't propagate XDG_RUNTIME_DIR even though the
        # user's Wayland socket still lives in the standard systemd runtime directory.
        if not os.environ.get("XDG_RUNTIME_DIR") and hasattr(os, "getuid"):
            runtime_dir = Path(f"/run/user/{os.getuid()}")
            if runtime_dir.is_dir():
                os.environ["XDG_RUNTIME_DIR"] = str(runtime_dir)
                notes.append(f"restored XDG_RUNTIME_DIR={runtime_dir}")

        wayland_session = bool(os.environ.get("WAYLAND_DISPLAY")) or (
            os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        )
        requested_platform = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()

        if wayland_session and requested_platform in ("", "wayland", "xcb"):
            # Qt accepts a semicolon-separated preference list. Prefer native Wayland,
            # but allow XWayland fallback when a launcher provides a broken environment.
            os.environ["QT_QPA_PLATFORM"] = "wayland;xcb"
            notes.append("QT_QPA_PLATFORM=wayland;xcb")
        elif not requested_platform and os.environ.get("DISPLAY"):
            os.environ["QT_QPA_PLATFORM"] = "xcb"
            notes.append("QT_QPA_PLATFORM=xcb")

    return notes


_QT_ENV_NOTES = prepare_qt_environment()

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QPushButton, QLabel,
    QVBoxLayout, QHBoxLayout, QWidget, QMessageBox,
    QDialog, QFormLayout, QLineEdit, QComboBox, QDialogButtonBox,
    QSystemTrayIcon, QMenu, QCheckBox, QSpinBox, QGroupBox, QSizePolicy,
    QTableWidget, QHeaderView, QScrollArea, QInputDialog
)
from PySide6.QtCore import QCoreApplication, QEvent, QThread, Signal, Slot, Qt, QTimer, QUrl
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtGui import QDesktopServices, QIcon, QAction

from bleak import BleakScanner, BleakClient
from pythonosc.udp_client import SimpleUDPClient
from pythonosc.osc_packet import OscPacket
from pythonosc.osc_bundle import OscBundle
from pythonosc.osc_message import OscMessage

import pyqtgraph as pg
from pyqtgraph.graphicsItems.DateAxisItem import DateAxisItem

# Pulsoid source (explicitly use the modern asyncio API; websockets 17 switched top-level aliases)
from websockets.asyncio.client import connect as websocket_connect

try:
    from pypresence import Presence
    from pypresence.types import StatusDisplayType
except ImportError:
    Presence = None
    StatusDisplayType = None


# -----------------------
# Constants
# -----------------------
APP_VERSION = "1.0"
HR_SERVICE_UUID = "0000180d-0000-1000-8000-00805f9b34fb"
HR_CHAR_UUID = "00002a37-0000-1000-8000-00805f9b34fb"
BATTERY_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
BATTERY_POLL_SECONDS = 5 * 60
BLE_SCAN_TIMEOUT_SECONDS = 10
BLE_SCAN_SETTLE_SECONDS = 3            # after the first monitor appears, wait for others nearby
PULSOID_WS_URL = "wss://dev.pulsoid.net/api/v1/data/real_time?access_token={token}"

# Reconnect / DBus churn controls
RECONNECT_COOLDOWN_SECONDS = 15       # prevents rapid retry storms
STREAMING_ICON_TIMEOUT_SECONDS = 5     # tray turns inactive if HR packets stop
DISCORD_UPDATE_INTERVAL_SECONDS = 15   # pypresence/Discord RPC update cadence
DISCORD_RETRY_INTERVAL_SECONDS = 30
OSC_INPUT_TIMEOUT_SECONDS = 15
OSC_INPUT_DEFAULT_PORT = 9011
OSC_INPUT_HR_PATH = "/avatar/parameters/HR"
OSC_INPUT_CONNECTED_PATH = "/avatar/parameters/isHRConnected"
OSC_INPUT_EXTRA_PATHS = ("/avatar/parameters/HeartBeatToggle", "/avatar/parameters/isHRBeat")
# "polar" is the original key for the BLE source; kept so existing configs still load.
SOURCE_NAMES = {"polar": "BLE Device", "pulsoid": "Pulsoid", "osc_input": "OSC Input / Relay"}
DEFAULT_DISCORD_APPLICATION_ID = "1582539659949383883"   # Public LucyHR Discord Application ID


# -----------------------
# Paths / Config
# -----------------------
APP_CONFIG_DIR = Path.home() / ".config" / "lucyhr"
APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = APP_CONFIG_DIR / "config.json"

LOG_DIR = Path.home() / ".local/share/LucyHR/logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "lucyhr.log"
CSV_DIR = LOG_DIR / "csv"
EXTREMES_FILE = LOG_DIR.parent / "hr_24h.json"

EXTREMES_WINDOW_SECONDS = 24 * 60 * 60
CSV_RETENTION_DAYS = (0, 30, 90, 180, 365)  # 0 = never delete

OUTPUT_PREFIX = "/avatar/parameters/"
OSC_TYPE_LABELS = {bool: "Bool", int: "Int", float: "Float", str: "Text"}
OUTPUT_TYPES = {"int": "Int", "bool": "Bool", "float": "Float (-1 to 1)", "float01": "Float (0 to 1)"}
# What can be sent: label, then {allowed type: suggested parameter name}. The first type is the default.
OUTPUT_VALUES = {
    "bpm": ("Heart rate", {"int": "hr/heart_rate", "float": "floatHR", "float01": "floatHR"}),
    "connected": ("Connected", {"bool": "isHRConnected", "int": "isHRConnected"}),
    "hundreds": ("Hundreds digit", {"int": "hr/hundreds_hr"}),
    "tens": ("Tens digit", {"int": "hr/tens_hr"}),
    "ones": ("Ones digit", {"int": "hr/ones_hr"}),
    "battery": ("Battery", {"int": "HRBattery", "float01": "HRBatteryFloat"}),
    "beat_pulse": ("Beat (blip)", {"bool": "isHRBeat"}),
    "beat_toggle": ("Beat (flip)", {"bool": "HeartBeatToggle"}),
}
BEAT_VALUES = ("beat_pulse", "beat_toggle")
STATUS_VALUES = ("connected", *BEAT_VALUES)  # describe the live stream, so always cleared when it ends
OUTPUT_PRESETS = {
    "lucyhr": ("LucyHR asset (default)", (("bpm", "int", "hr/heart_rate"),)),
    "iron_heart": ("iron-heart compatible", (
        ("bpm", "int", "HR"), ("bpm", "float", "floatHR"), ("connected", "bool", "isHRConnected"),
        ("beat_pulse", "bool", "isHRBeat"), ("beat_toggle", "bool", "HeartBeatToggle"),
        ("battery", "int", "HRBattery"), ("battery", "float01", "HRBatteryFloat"))),
}

BEAT_PULSE_MS = 100
BEAT_MIN_INTERVAL_MS = 200     # 300 BPM
BEAT_MAX_INTERVAL_MS = 3000    # 20 BPM
RR_MAX_AGE_SECONDS = 5         # then fall back to timing beats from BPM


def value_available(value, source):
    """Only Bluetooth monitors report a battery level to LucyHR."""
    return value in OUTPUT_VALUES and (value != "battery" or source == "polar")


def preset_profile(preset, source, taken=()):
    """Rows for a preset, leaving out anything unavailable or already sent by the relay."""
    return [{"value": value, "type": kind, "name": name} for value, kind, name in OUTPUT_PRESETS[preset][1]
            if value_available(value, source) and OUTPUT_PREFIX + name not in taken]


def default_output_profile():
    return preset_profile("lucyhr", "polar")

DEFAULT_CONFIG = {
    "source": "polar",        # "polar" (any BLE monitor), "pulsoid", or "osc_input"
    "ble_device_address": "",  # last used BLE monitor; blank = auto-detect
    "ble_device_name": "",
    "pulsoid_token": "",
    "osc_host": "127.0.0.1",
    "osc_ports": [9000],      # list of ints
    "osc_input_host": "0.0.0.0",  # IPv4 listener; LAN enabled only when this source starts
    "osc_input_port": OSC_INPUT_DEFAULT_PORT,
    "osc_input_sender": "",     # optional allowed phone IP; otherwise pin first valid sender
    "osc_input_hr_path": OSC_INPUT_HR_PATH,
    "osc_input_connected_path": OSC_INPUT_CONNECTED_PATH,
    "osc_input_extra_paths": list(OSC_INPUT_EXTRA_PATHS),
    "osc_input_relay": True,
    "osc_output_profiles": {source: default_output_profile() for source in SOURCE_NAMES},
    "osc_relay_mappings": {},  # input full address -> {name: full address, enabled: bool}
    "zero_on_disconnect": True,
    "theme": "dark",          # "dark" or "light"
    "discord_rpc_enabled": True,
    "discord_application_id": DEFAULT_DISCORD_APPLICATION_ID,
    "close_to_tray": True,
    "minimize_to_tray": True,
    "csv_log_enabled": False,
    "csv_retention_days": 0,  # one of CSV_RETENTION_DAYS; 0 = never delete
}


def resource_path(filename: str) -> Path:
    """Resolve bundled/source/package assets across PyInstaller, AppImage, and native installs."""
    candidates = []

    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        candidates.append(Path(bundle_dir) / filename)

    try:
        candidates.append(Path(__file__).resolve().parent / "icons" / filename)
    except NameError:
        pass

    candidates.extend([
        Path("/usr/share/lucyhr") / filename,
        Path("/usr/share/icons/hicolor/128x128/apps") / filename,
    ])

    for candidate in candidates:
        if candidate.exists():
            return candidate

    return candidates[0] if candidates else Path(filename)


def valid_osc_path(path: str) -> bool:
    """Exact OSC address, not an address pattern."""
    return (isinstance(path, str) and path.startswith("/") and len(path) > 1
            and not any(c.isspace() or c in "*?[]{},#\x00" for c in path))


def output_address(name):
    """Allow a VRChat parameter name or its full avatar OSC address."""
    name = name.strip() if isinstance(name, str) else ""
    address = name if name.startswith("/") else OUTPUT_PREFIX + name
    if not address.startswith(OUTPUT_PREFIX) or len(address) <= len(OUTPUT_PREFIX) or not valid_osc_path(address):
        raise ValueError("Enter a nonempty VRChat parameter name (or /avatar/parameters/... address).")
    return address


def expand_address(name):
    """Full address for a name typed in settings; validation happens separately."""
    name = name.strip()
    return name if not name or name.startswith("/") else OUTPUT_PREFIX + name


def short_address(address):
    """What settings shows: names without the usual avatar prefix."""
    return address.removeprefix(OUTPUT_PREFIX) or address


def relay_address(name):
    # Relay also supports explicit non-avatar OSC paths, as in the original receiver.
    name = name.strip() if isinstance(name, str) else ""
    address = name if name.startswith("/") else output_address(name)
    if not valid_osc_path(address):
        raise ValueError("Enter an exact outgoing OSC address.")
    return address


def normalize_output_profile(saved, source):
    """Return valid rows from a saved profile, converting the original fixed-field format."""
    if isinstance(saved, dict):
        saved = [{"value": key, "type": "int", "name": row.get("name")}
                 for key, row in ((key, saved.get(key, {})) for key in ("bpm", "hundreds", "tens", "ones"))
                 if isinstance(row, dict) and row.get("enabled", key == "bpm")]
    if not isinstance(saved, list):
        return default_output_profile()
    rows = []
    for row in saved:
        if (not isinstance(row, dict) or not isinstance(row.get("value"), str)
                or not value_available(row["value"], source)):
            continue
        types = OUTPUT_VALUES[row["value"]][1]
        kind = row.get("type")
        if not isinstance(kind, str) or kind not in types:
            kind = next(iter(types))
        name = row.get("name")
        try:
            output_address(name)
        except ValueError:
            name = types[kind]
        rows.append({"value": row["value"], "type": kind, "name": name})
    return rows


def output_rows(cfg, source):
    """Return [(value, type, address)] for everything generated for this source."""
    profile = cfg.get("osc_output_profiles", {}).get(source, default_output_profile())
    return [(row["value"], row["type"], output_address(row["name"])) for row in profile
            if value_available(row["value"], source)]


def generated_bpm_addresses(cfg):
    """Integer BPM outputs, which may share an address with the relayed heart rate."""
    return {address for value, kind, address in output_rows(cfg, "osc_input") if (value, kind) == ("bpm", "int")}


def relay_inputs(cfg):
    return list(dict.fromkeys(path for path in [cfg.get("osc_input_hr_path", OSC_INPUT_HR_PATH),
        cfg.get("osc_input_connected_path", OSC_INPUT_CONNECTED_PATH), *cfg.get("osc_input_extra_paths", [])] if path))


def relay_routes(cfg):
    if not cfg.get("osc_input_relay", True):
        return {}
    result = {}
    mappings = cfg.get("osc_relay_mappings", {})
    for path in relay_inputs(cfg):
        row = mappings.get(path, {"name": path, "enabled": True})
        if row.get("enabled", True):
            result[path] = relay_address(row.get("name", path))
    return result


def validate_output_config(cfg):
    for source in SOURCE_NAMES:
        addresses = [address for _, _, address in output_rows(cfg, source)]
        for address in addresses:
            if addresses.count(address) > 1:
                raise ValueError(f"{SOURCE_NAMES[source]} sends {address} more than once. Rename or remove one.")
    routes = relay_routes(cfg)
    if len(set(routes.values())) != len(routes):
        raise ValueError("Two relay inputs cannot share the same outgoing address.")
    outputs = {address for _, _, address in output_rows(cfg, "osc_input")}
    for path, target in routes.items():
        if target in outputs and not (path == cfg.get("osc_input_hr_path") and target in generated_bpm_addresses(cfg)):
            raise ValueError(f"{target} is already being forwarded in OSC Input / Relay. "
                             "Rename or remove the one you added, or stop forwarding it.")


def output_value(value, kind, bpm, battery=0):
    if value == "bpm":
        if kind == "int":
            return bpm
        fraction = min(bpm, 255) / 255
        return fraction if kind == "float01" else fraction * 2 - 1
    if value == "connected":
        return bpm > 0 if kind == "bool" else int(bpm > 0)
    if value == "battery":
        return battery if kind == "int" else battery / 100
    return (bpm // {"hundreds": 100, "tens": 10, "ones": 1}[value]) % 10


def bpm_messages(cfg, source, bpm, battery=None):
    """Messages for one live reading. Beats are timed separately; unknown battery is not sent."""
    rows = [row for row in output_rows(cfg, source)
            if row[0] not in BEAT_VALUES and not (row[0] == "battery" and battery is None)]
    # Connected goes last, so an asset never appears before it has a number to show.
    rows.sort(key=lambda row: row[0] == "connected")
    return [(address, output_value(value, kind, bpm, battery)) for value, kind, address in rows]


def beat_messages(cfg, source, pulse, toggle):
    state = {"beat_pulse": pulse, "beat_toggle": toggle}
    return [(address, state[value]) for value, _, address in output_rows(cfg, source) if value in state]


def reset_messages(cfg, source):
    """Messages that end a stream. Status always clears; numbers only if the user wants zeros."""
    rows = output_rows(cfg, source)
    messages = {address: False if value in BEAT_VALUES else output_value(value, kind, 0)
                for value, kind, address in rows if value in STATUS_VALUES}
    if cfg.get("zero_on_disconnect", True):
        messages.update((address, output_value(value, kind, 0))
                        for value, kind, address in rows if value not in STATUS_VALUES)
        if source == "osc_input":
            target = relay_routes(cfg).get(cfg.get("osc_input_hr_path"))
            if target:
                messages[target] = 0
    return list(messages.items())


def parse_hr_measurement(data):
    """Decode a Bluetooth Heart Rate Measurement into (bpm, latest beat interval in ms or None)."""
    if len(data) < 2:
        return None
    flags = data[0]
    offset = 3 if flags & 0x01 else 2  # uint16 or uint8 heart rate
    if len(data) < offset:
        return None
    bpm = int.from_bytes(data[1:offset], "little")
    if flags & 0x08:  # energy expended
        offset += 2
    rr_ms = None
    if flags & 0x10:  # one or more RR intervals, in 1/1024 s, oldest first
        for i in range(offset, len(data) - 1, 2):
            raw = int.from_bytes(data[i:i + 2], "little")
            if raw:
                rr_ms = round(raw * 1000 / 1024)
    return bpm, rr_ms


def remap_relay_packet(packet, cfg, reset_pending=False):
    """Keep original packets intact where possible; preserve argument types on rename.

    The generated integer BPM wins if its address matches the HR relay target.
    A pending disconnect reset also owns the explicit zero HR message.
    """
    routes = relay_routes(cfg)
    bpm_targets = generated_bpm_addresses(cfg)
    hr_path = cfg.get("osc_input_hr_path")
    messages = [timed.message for timed in OscPacket(packet.dgram).messages]
    result = []
    unchanged = True
    for message in messages:
        path = message.address
        target = routes.get(path)
        if not target:
            unchanged = False
            continue
        if path == hr_path:
            zero = message.params == [0]
            if ((not zero and target in bpm_targets)
                    or (zero and reset_pending and cfg.get("zero_on_disconnect", True))):
                unchanged = False
                continue
        if target != path:
            unchanged = False
            # OSC address is a NUL-terminated, four-byte padded UTF-8 string.
            raw = message.dgram
            end = (raw.index(b"\x00") + 4) & ~3
            prefix = target.encode("utf-8") + b"\x00"
            prefix += b"\x00" * (-len(prefix) % 4)
            message = OscMessage(prefix + raw[end:])
        result.append(message)
    return [packet] if unchanged and result else result


def parse_output_ports(value):
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",")]
    elif type(value) is int:
        value = [value]
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("Enter one or more OSC output ports (1–65535), separated by commas.")
    ports = []
    for part in value:
        if type(part) is not int and not (isinstance(part, str) and part.isascii() and part.isdigit()):
            raise ValueError("OSC output ports must be whole numbers from 1 to 65535.")
        port = int(part)
        if not 1 <= port <= 65535:
            raise ValueError("OSC output ports must be between 1 and 65535.")
        if port not in ports:
            ports.append(port)
    return ports


def validate_osc_input_config(cfg):
    """Reject invalid IPv4 settings and feedback-prone input/output port overlap."""
    try:
        bind_ip = ipaddress.IPv4Address(cfg["osc_input_host"])
        sender_text = cfg.get("osc_input_sender", "")
        sender_ip = ipaddress.IPv4Address(sender_text) if sender_text else None
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError("OSC listen address and optional sender must be IPv4 addresses.") from exc
    if bind_ip.is_multicast or str(bind_ip) == "255.255.255.255":
        raise ValueError("OSC listen address must be a local IPv4 address or 0.0.0.0.")
    if sender_ip is not None and (sender_ip.is_unspecified or sender_ip.is_multicast or str(sender_ip) == "255.255.255.255"):
        raise ValueError("Allowed sender must be a specific IPv4 address (such as your phone's IP).")
    port = cfg.get("osc_input_port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("OSC listen port must be between 1 and 65535.")
    if port in parse_output_ports(cfg.get("osc_ports", [9000])):
        raise ValueError("OSC listen and output ports must be different to prevent feedback loops.")
    hr_path = cfg.get("osc_input_hr_path")
    connected_path = cfg.get("osc_input_connected_path", "")
    if not valid_osc_path(hr_path):
        raise ValueError("Enter an exact OSC heart-rate address starting with /.")
    if connected_path and (not valid_osc_path(connected_path) or connected_path == hr_path):
        raise ValueError("The optional connection-status input must be an exact OSC address different from the heart-rate input.")
    extra = cfg.get("osc_input_extra_paths", [])
    if not isinstance(extra, (list, tuple)) or any(not valid_osc_path(path) for path in extra):
        raise ValueError("Extra relay addresses must be exact OSC addresses separated by commas.")
    if hr_path in extra or (connected_path and connected_path in extra):
        raise ValueError("Extra relay addresses must differ from heart-rate and connection-status inputs.")
    validate_output_config(cfg)


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        save_config(DEFAULT_CONFIG)
        return copy.deepcopy(DEFAULT_CONFIG)

    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg.update(data or {})

        try:
            cfg["osc_ports"] = parse_output_ports(cfg.get("osc_ports", [9000]))
        except ValueError:
            cfg["osc_ports"] = [9000]
        for key in ("osc_host", "osc_input_host", "osc_input_sender", "osc_input_hr_path", "osc_input_connected_path"):
            if not isinstance(cfg.get(key), str):
                cfg[key] = DEFAULT_CONFIG[key]
            cfg[key] = cfg[key].strip()
        cfg["osc_host"] = cfg["osc_host"] or "127.0.0.1"
        cfg["osc_input_host"] = cfg["osc_input_host"] or "0.0.0.0"
        if type(cfg.get("osc_input_port")) is not int or not 1 <= cfg["osc_input_port"] <= 65535:
            cfg["osc_input_port"] = OSC_INPUT_DEFAULT_PORT
        if not valid_osc_path(cfg["osc_input_hr_path"]):
            cfg["osc_input_hr_path"] = OSC_INPUT_HR_PATH
        if not isinstance(cfg.get("osc_input_extra_paths"), list) or any(not valid_osc_path(path) for path in cfg["osc_input_extra_paths"]):
            cfg["osc_input_extra_paths"] = list(OSC_INPUT_EXTRA_PATHS)
        cfg["osc_input_relay"] = bool(cfg.get("osc_input_relay", True))
        cfg["zero_on_disconnect"] = bool(cfg.get("zero_on_disconnect", True))
        profiles = cfg.get("osc_output_profiles")
        if not isinstance(profiles, dict):
            profiles = {}
        cfg["osc_output_profiles"] = {source: normalize_output_profile(profiles.get(source), source)
                                      for source in SOURCE_NAMES}
        mappings = cfg.get("osc_relay_mappings")
        cfg["osc_relay_mappings"] = {}
        if isinstance(mappings, dict):
            for path, row in mappings.items():
                if valid_osc_path(path) and isinstance(row, dict):
                    try:
                        target = relay_address(row.get("name", path))
                    except ValueError:
                        target = path
                    cfg["osc_relay_mappings"][path] = {"name": target, "enabled": bool(row.get("enabled", True))}
        try:
            validate_output_config(cfg)
        except ValueError as exc:
            logger.warning("Invalid saved OSC output mapping; using defaults: %s", exc)
            cfg["osc_output_profiles"] = {source: default_output_profile() for source in SOURCE_NAMES}
            cfg["osc_relay_mappings"] = {}
            # A custom input may still collide with a default generated output.
            try:
                validate_output_config(cfg)
            except ValueError:
                cfg["osc_input_relay"] = False

        if cfg.get("theme") not in ("dark", "light"):
            cfg["theme"] = "dark"
        if cfg.get("source") not in SOURCE_NAMES:
            cfg["source"] = "polar"
        if not isinstance(cfg.get("pulsoid_token", ""), str):
            cfg["pulsoid_token"] = ""
        for key in ("ble_device_address", "ble_device_name"):
            if not isinstance(cfg.get(key), str):
                cfg[key] = ""
        cfg["discord_rpc_enabled"] = bool(cfg.get("discord_rpc_enabled", True))
        for key in ("close_to_tray", "minimize_to_tray", "csv_log_enabled"):
            cfg[key] = bool(cfg[key])
        # Never guess at a deletion period: anything unrecognized means "never".
        if type(cfg["csv_retention_days"]) is not int or cfg["csv_retention_days"] not in CSV_RETENTION_DAYS:
            cfg["csv_retention_days"] = 0
        if not isinstance(cfg.get("discord_application_id", ""), str) or not cfg.get("discord_application_id", "").strip():
            # Migrate older configs that stored an empty development/test App ID.
            cfg["discord_application_id"] = DEFAULT_DISCORD_APPLICATION_ID

        return cfg
    except Exception:
        return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    safe = copy.deepcopy(DEFAULT_CONFIG)
    safe.update(cfg or {})
    APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(safe, indent=2), encoding="utf-8")


# -----------------------
# Logging (rotating logs)
# -----------------------
logger = logging.getLogger("lucyhr")
logger.setLevel(logging.INFO)

if not logger.handlers:
    handler = RotatingFileHandler(
        str(LOG_FILE),
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=2,             # keep 3 total logs: lucyhr.log, .1, .2
        encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)

logger.propagate = False

for _note in _QT_ENV_NOTES:
    logger.info("Qt environment bootstrap: %s", _note)


# -----------------------
# Rolling 24-hour high / low
# -----------------------
class RollingExtremes:
    """High and low BPM over the last 24 hours, kept across restarts.

    Each deque holds only readings that are, or could still become, the extreme once
    older ones expire, so memory stays small however long the app runs.
    """
    def __init__(self, path):
        self.path = path
        self.highs = deque()  # (timestamp, bpm), bpm never increasing
        self.lows = deque()   # (timestamp, bpm), bpm never decreasing
        self.dirty = False
        self._load()

    @staticmethod
    def _push(entries, ts, bpm, sign):
        while entries and (bpm - entries[-1][1]) * sign > 0:
            entries.pop()
        # Repeats are kept so the value survives its first occurrence expiring,
        # but one per minute is plenty.
        if entries and entries[-1][1] == bpm and 0 <= ts - entries[-1][0] < 60:
            return
        entries.append((ts, bpm))

    def add(self, ts, bpm):
        self._push(self.highs, ts, bpm, 1)
        self._push(self.lows, ts, bpm, -1)
        self.dirty = True

    def current(self, now):
        """Return ((timestamp, bpm), (timestamp, bpm)) for high and low, or None for each."""
        for entries in (self.highs, self.lows):
            while entries and entries[0][0] <= now - EXTREMES_WINDOW_SECONDS:
                entries.popleft()
        return (self.highs[0] if self.highs else None, self.lows[0] if self.lows else None)

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            now = time.time()
            for key, sign in (("highs", 1), ("lows", -1)):
                for ts, bpm in data[key]:
                    if type(bpm) is int and bpm > 0 and now - EXTREMES_WINDOW_SECONDS < float(ts) <= now:
                        self._push(getattr(self, key), float(ts), bpm, sign)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Ignoring unreadable 24-hour high/low history: %s", exc)
            self.highs.clear()
            self.lows.clear()

    def save(self):
        if not self.dirty:
            return
        self.current(time.time())
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps({"highs": list(self.highs), "lows": list(self.lows)}),
                                 encoding="utf-8")
            temporary.replace(self.path)
            self.dirty = False
        except OSError as exc:
            logger.warning("Could not save 24-hour high/low history: %s", exc)


# -----------------------
# CSV heart rate log
# -----------------------
class CsvLog:
    """One CSV file per app run, created when the first reading arrives."""
    NAME_PATTERN = re.compile(r"lucyhr_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.csv")

    def __init__(self, directory):
        self.directory = directory
        self.path = None
        self.file = None
        self.failed = False

    def write(self, ts, bpm, battery):
        if self.failed:
            return
        when = datetime.fromtimestamp(ts)
        try:
            if self.file is None:
                self.directory.mkdir(parents=True, exist_ok=True)
                if self.path is None:
                    self.path = self.directory / f"lucyhr_{when:%Y-%m-%d_%H-%M-%S}.csv"
                # Line buffered, so a crash loses at most the row being written.
                self.file = open(self.path, "a", encoding="utf-8", newline="", buffering=1)
                if self.file.tell() == 0:
                    self.file.write("Timestamp,BPM,Battery Level\n")
                logger.info("Writing CSV log: %s", self.path)
            self.file.write(f"{when:%Y-%m-%d %H:%M:%S},{bpm},{'' if battery is None else battery}\n")
        except OSError as exc:
            logger.error("CSV logging stopped: %s", exc)
            self.close()
            self.failed = True  # retried when settings are saved or the app restarts

    def close(self):
        if self.file is not None:
            try:
                self.file.close()
            except OSError as exc:
                logger.error("Error closing CSV log: %s", exc)
            self.file = None

    def cull(self, days):
        """Delete LucyHR's own CSV logs last written more than `days` ago; 0 keeps everything."""
        if days <= 0 or not self.directory.is_dir():
            return
        cutoff = time.time() - days * 24 * 60 * 60
        removed = 0
        try:
            for path in list(self.directory.iterdir()):
                if path == self.path or not self.NAME_PATTERN.fullmatch(path.name):
                    continue
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
        except OSError as exc:
            logger.error("Error deleting old CSV logs: %s", exc)
        if removed:
            logger.info("Deleted %s CSV log(s) older than %s days.", removed, days)


# -----------------------
# Graph Axis: HH:MM:SS
# -----------------------
class TimeAxis(DateAxisItem):
    def tickStrings(self, values, scale, spacing):
        out = []
        for v in values:
            try:
                out.append(datetime.fromtimestamp(v).strftime("%H:%M:%S"))
            except Exception:
                out.append("")
        return out


# -----------------------
# ViewBox with "user interacted" hook
# -----------------------
class LiveViewBox(pg.ViewBox):
    def __init__(self, on_user_interaction=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._on_user_interaction = on_user_interaction

    def _touch(self):
        if callable(self._on_user_interaction):
            self._on_user_interaction()

    def mouseDragEvent(self, ev, axis=None):
        self._touch()
        super().mouseDragEvent(ev, axis=axis)

    def wheelEvent(self, ev, axis=None):
        self._touch()
        super().wheelEvent(ev, axis=axis)

    def mouseClickEvent(self, ev):
        self._touch()
        super().mouseClickEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        self._touch()
        super().mouseDoubleClickEvent(ev)


# -----------------------
# Worker thread: BLE heart rate monitor
# -----------------------
class BleWorker(QThread):
    """Stream from any monitor implementing the standard Bluetooth Heart Rate Service."""
    heart_rate_signal = Signal(int)
    status_signal = Signal(str)
    device_connected_signal = Signal(str, str)  # address, name
    choose_device_signal = Signal(object)  # list of (address, name, rssi); worker then ends
    discovery_rssi_signal = Signal(object)  # int or None; RSSI captured during discovery only
    battery_signal = Signal(int)  # percent; never emitted if the monitor doesn't report it
    rr_signal = Signal(int)  # ms between the latest beats; never emitted if the monitor doesn't report it

    def __init__(self, device_address="", device_name="", reconnecting=False):
        super().__init__()
        self.device_address = device_address
        self.device_name = device_name
        self.reconnecting = reconnecting
        self.loop = None
        self.task = None
        self.running = True

    def run(self):
        if not self.running:
            return
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self.run_ble())
        if not self.running:
            self.task.cancel()
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            # Expected when the GUI stops/restarts the worker.
            logger.info("BLE worker task cancelled.")
        except Exception as exc:
            if self.running:
                logger.exception("BLE worker error.")
                self.status_signal.emit(f"Connection error: {exc}")
        finally:
            try:
                pending = asyncio.all_tasks(loop=self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self.task = None
            try:
                self.loop.close()
            except Exception:
                pass
            self.loop = None

    async def run_ble(self):
        wanted = self.device_name or "heart rate monitor"
        self.status_signal.emit(f"Searching for {wanted}...")
        logger.info(f"Searching for {wanted}...")

        found = await self.scan()
        match = found.get(self.device_address.casefold())
        if match is None and not self.device_address and len(found) == 1:
            match = next(iter(found.values()))
        if match is None:
            # Never silently swap a saved monitor for another one, and don't interrupt
            # automatic reconnects just because someone else's monitor is in range.
            if found and not (self.device_address and self.reconnecting):
                self.choose_device_signal.emit(
                    [(device.address, name, rssi) for device, name, rssi in found.values()])
                return
            text = f"{self.device_name or 'Heart rate monitor'} not found."
            self.status_signal.emit(text)
            logger.error(text)
            return

        device, name, discovery_rssi = match
        self.discovery_rssi_signal.emit(discovery_rssi)

        self.status_signal.emit(f"Connecting to {name}...")
        logger.info(f"Connecting to {name} ({device.address})")

        disconnected = asyncio.Event()
        running_loop = asyncio.get_running_loop()

        def handle_disconnect(_client):
            # Bleak may invoke this from backend callback code; schedule safely onto this worker loop.
            try:
                running_loop.call_soon_threadsafe(disconnected.set)
            except RuntimeError:
                pass

        client = BleakClient(device, timeout=20.0, disconnected_callback=handle_disconnect)
        battery_task = None
        try:
            await client.connect()
            logger.info("Connected. Starting HR notifications.")

            def handle_hr(_, data: bytearray):
                reading = parse_hr_measurement(data)
                if reading is None:
                    return
                bpm, rr_ms = reading
                if rr_ms is not None:
                    self.rr_signal.emit(rr_ms)
                self.heart_rate_signal.emit(bpm)

            await client.start_notify(HR_CHAR_UUID, handle_hr)
            self.device_connected_signal.emit(device.address, name)
            self.status_signal.emit("Connected. Streaming heart rate...")
            # Separate task: a slow or missing battery service must not affect heart rate.
            battery_task = asyncio.create_task(self.watch_battery(client))

            # Cancellation from stop() interrupts this immediately. A real BLE disconnect wakes it too.
            await disconnected.wait()
            if self.running:
                logger.warning(f"{name} disconnected unexpectedly.")
                self.status_signal.emit(f"Connection error: {name} disconnected")

        except asyncio.CancelledError:
            logger.info("BLE worker cancelled (reconnect/shutdown).")
            raise
        except TimeoutError:
            logger.exception(f"Timed out connecting to {name}.")
            self.status_signal.emit(f"Connection error: timed out connecting to {name}")
        except Exception as e:
            tb = traceback.format_exc()
            logger.error(f"Connection error: {e}\n{tb}")
            self.status_signal.emit(f"Connection error: {e}")
        finally:
            if battery_task is not None:
                battery_task.cancel()
            if client.is_connected:
                try:
                    await client.disconnect()
                except Exception:
                    logger.exception("Error while disconnecting BLE monitor during worker cleanup.")

    async def watch_battery(self, client):
        """Report the optional standard Battery Level; any failure just leaves it unreported."""
        def handle_battery(_, data):
            if data and data[0] <= 100:
                self.battery_signal.emit(data[0])

        try:
            if client.services.get_characteristic(BATTERY_CHAR_UUID) is None:
                logger.info("Monitor does not report a battery level.")
                return
            try:
                await client.start_notify(BATTERY_CHAR_UUID, handle_battery)
            except Exception as exc:
                # Optional for monitors, and BlueZ may reserve it for itself.
                logger.info("No battery notifications, polling only: %s", exc)
            while True:
                try:
                    handle_battery(None, await client.read_gatt_char(BATTERY_CHAR_UUID))
                except Exception as exc:
                    logger.info("Could not read battery level: %s", exc)
                await asyncio.sleep(BATTERY_POLL_SECONDS)
        except Exception as exc:
            logger.warning("Battery monitoring stopped: %s", exc)

    async def scan(self):
        """Return {casefolded address: (device, name, rssi)} for heart rate monitors in range.

        Stops as soon as the saved monitor is seen. With no saved monitor, stops shortly
        after the first one appears so that others nearby can be offered too.
        """
        target = self.device_address.casefold()
        found = {}
        ready = asyncio.Event()

        def on_advertisement(device, advertisement_data):
            key = device.address.casefold()
            name = advertisement_data.local_name or device.name or ""
            services = {uuid.lower() for uuid in advertisement_data.service_uuids}
            # The name check covers H10 advertisements that omit the service UUID.
            if not (key == target or key in found or HR_SERVICE_UUID in services
                    or name.startswith("Polar H10")):
                return
            if not name:
                # Names can arrive in a later packet than the service UUID.
                name = found[key][1] if key in found else "Heart rate monitor"
            found[key] = (device, name, advertisement_data.rssi)
            if not target or key == target:
                ready.set()

        async with BleakScanner(detection_callback=on_advertisement):
            try:
                await asyncio.wait_for(ready.wait(), BLE_SCAN_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                return found
            if not target:
                await asyncio.sleep(BLE_SCAN_SETTLE_SECONDS)
        return found

    def stop(self):
        self.running = False
        loop = self.loop
        task = self.task
        if loop is not None and task is not None and not task.done():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass


# -----------------------
# Worker thread: Pulsoid (WebSocket)
# -----------------------
class PulsoidWorker(QThread):
    heart_rate_signal = Signal(int)
    status_signal = Signal(str)

    def __init__(self, token: str):
        super().__init__()
        self.loop = None
        self.task = None
        self.running = True
        self.token = token.strip()

    def run(self):
        if not self.running:
            return
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self.run_ws())
        if not self.running:
            self.task.cancel()
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            logger.info("Pulsoid worker task cancelled.")
        finally:
            try:
                pending = asyncio.all_tasks(loop=self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self.task = None
            try:
                self.loop.close()
            except Exception:
                pass
            self.loop = None

    def stop(self):
        self.running = False
        loop = self.loop
        task = self.task
        if loop is not None and task is not None and not task.done():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

    async def run_ws(self):
        if not self.token:
            self.status_signal.emit("Pulsoid token not set (open Settings).")
            logger.error("Pulsoid token not set.")
            return

        url = PULSOID_WS_URL.format(token=self.token)
        self.status_signal.emit("Connecting to Pulsoid...")
        logger.info("Connecting to Pulsoid WebSocket...")

        try:
            async with websocket_connect(url, ping_interval=20, ping_timeout=20, open_timeout=15) as ws:
                self.status_signal.emit("Connected. Streaming heart rate (Pulsoid)...")
                logger.info("Pulsoid connected. Listening for HR...")

                while self.running:
                    msg = await ws.recv()

                    bpm = None
                    try:
                        data = json.loads(msg)
                        bpm = data.get("data", {}).get("heart_rate", None)
                        if bpm is None and "heart_rate" in data:
                            bpm = data.get("heart_rate")
                    except Exception:
                        try:
                            bpm = int(str(msg).strip())
                        except Exception:
                            bpm = None

                    if bpm is not None:
                        try:
                            self.heart_rate_signal.emit(int(bpm))
                        except (TypeError, ValueError):
                            logger.warning("Pulsoid returned a non-integer heart-rate value: %r", bpm)

        except asyncio.CancelledError:
            logger.info("Pulsoid worker cancelled (reconnect/shutdown).")
            raise
        except Exception as e:
            detail = str(e).replace(self.token, "[redacted]")
            logger.error("Pulsoid connection error: %s", detail)
            self.status_signal.emit(f"Connection error: {detail}")



# -----------------------
# Worker thread: OSC input / relay (UDP)
# -----------------------
def decode_osc_input(data: bytes, hr_path: str, connected_path: str, extra_paths):
    """Return validated events and relay objects. Never relay unlisted addresses.

    The default paths match HeartOSC. Pure allowed bundles are kept intact; mixed
    bundles are filtered down to their allowed messages. Output collisions are
    handled after mapping, so an allowed input can be renamed freely.
    """
    if not data or len(data) > 16384:
        return [], [], False
    try:
        messages = [timed.message for timed in OscPacket(data).messages]
        if not messages or len(messages) > 128:
            return [], [], False
        events = []
        relay = []
        accepted = False
        extra = set(extra_paths)
        for message in messages:
            address = message.address
            args = message.params
            if address == hr_path:
                # Integer BPM, or an integral OSC float. bool, NaN, negative and
                # implausible readings must not contaminate the graph or Discord.
                if len(args) != 1 or type(args[0]) not in (int, float):
                    continue
                value = args[0]
                if not 0 <= value <= 300 or int(value) != value:
                    continue
                events.append(("hr", int(value)) if value else ("disconnected", None))
            elif connected_path and address == connected_path:
                if len(args) != 1 or not (type(args[0]) is bool or (type(args[0]) is int and args[0] in (0, 1))):
                    continue
                events.append(("connected" if args[0] else "disconnected", None))
            elif address not in extra:
                continue
            accepted = True
            relay.append(message)
        if relay and len(relay) == len(messages) and OscBundle.dgram_is_bundle(data):
            relay = [OscBundle(data)]
        return events, relay, accepted
    except Exception:
        # A UDP listener sees arbitrary bytes. A malformed OSC datagram must not
        # stop the worker (or fill the rotating log with remote-controlled spam).
        return [], [], False


class OscInputWorker(QThread):
    heart_rate_signal = Signal(int)
    status_signal = Signal(str)
    relay_signal = Signal(object)
    stream_lost_signal = Signal(str)
    connection_signal = Signal(bool)

    def __init__(self, cfg, timeout_seconds=OSC_INPUT_TIMEOUT_SECONDS):
        super().__init__()
        self.host = cfg["osc_input_host"]
        self.port = cfg["osc_input_port"]
        self.allowed_sender = cfg.get("osc_input_sender", "")
        self.hr_path = cfg["osc_input_hr_path"]
        self.connected_path = cfg.get("osc_input_connected_path", "")
        self.extra_paths = tuple(cfg.get("osc_input_extra_paths", []))
        self.timeout_seconds = timeout_seconds
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        if self._stop_event.is_set():
            return
        pinned_sender = None
        last_valid = None
        streaming = False
        announced_connected = False
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
                # No SO_REUSEADDR: an existing listener is an error, not a second
                # consumer. Windows also offers explicit exclusive binding.
                if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind((self.host, self.port))
                listener.settimeout(0.25)
                self.status_signal.emit(f"Listening for OSC on {self.host}:{self.port} (waiting for HR)")
                while not self._stop_event.is_set():
                    # Only valid BPM refreshes a live stream. Heartbeat toggles or
                    # unrelated LAN traffic cannot keep a dead stream alive.
                    if last_valid is not None and time.monotonic() - last_valid >= self.timeout_seconds:
                        if streaming or announced_connected:
                            streaming = False
                            announced_connected = False
                            self.stream_lost_signal.emit("No OSC heart rate received; waiting for sender")
                        pinned_sender = None
                        last_valid = None
                    try:
                        data, peer = listener.recvfrom(65535)
                    except socket.timeout:
                        continue
                    if self._stop_event.is_set():
                        break
                    sender = peer[0]
                    if self.allowed_sender and sender != self.allowed_sender:
                        continue
                    if pinned_sender and sender != pinned_sender:
                        continue
                    events, relay, accepted = decode_osc_input(
                        data, self.hr_path, self.connected_path, self.extra_paths)
                    if not accepted:
                        continue
                    if pinned_sender is None:
                        pinned_sender = sender
                        last_valid = time.monotonic()
                    for packet in relay:
                        self.relay_signal.emit(packet)
                    for kind, bpm in events:
                        if kind == "hr":
                            last_valid = time.monotonic()
                            if not streaming:
                                streaming = True
                                self.status_signal.emit(f"Connected. Receiving OSC from {sender}")
                            self.heart_rate_signal.emit(bpm)
                        elif kind == "connected":
                            announced_connected = True
                            self.connection_signal.emit(True)
                        else:
                            was_live = streaming or announced_connected
                            streaming = False
                            announced_connected = False
                            self.connection_signal.emit(False)
                            if was_live:
                                self.stream_lost_signal.emit("OSC sender disconnected; waiting for HR")
                    # Explicit disconnect keeps the socket listening; the sender
                    # pin expires naturally if no further HR arrives.
        except OSError as exc:
            if not self._stop_event.is_set():
                logger.error("OSC listener error on %s:%s: %s", self.host, self.port, exc)
                self.status_signal.emit(f"OSC listener error on {self.host}:{self.port}: {exc}")
        finally:
            logger.info("OSC listener stopped (%s:%s).", self.host, self.port)


# -----------------------
# Worker thread: Discord Rich Presence
# -----------------------
class DiscordPresenceWorker(QThread):
    status_signal = Signal(str)

    def __init__(self, application_id: str):
        super().__init__()
        self.application_id = application_id.strip()
        self.running = True
        self._lock = threading.Lock()
        self._latest_bpm = None
        self._source = "polar"
        self._rpc = None
        # Wake the worker immediately when a stream starts/stops. Routine BPM changes
        # remain rate-limited to DISCORD_UPDATE_INTERVAL_SECONDS.
        self._presence_event = threading.Event()

    def set_heart_rate(self, bpm: int, source: str):
        with self._lock:
            stream_was_idle = self._latest_bpm is None
            self._latest_bpm = int(bpm)
            self._source = source
        if stream_was_idle:
            self._presence_event.set()

    def clear_heart_rate(self):
        with self._lock:
            had_heart_rate = self._latest_bpm is not None
            self._latest_bpm = None
        if had_heart_rate:
            self._presence_event.set()

    def stop(self):
        self.running = False
        self._presence_event.set()

    def _snapshot(self):
        with self._lock:
            return self._latest_bpm, self._source

    def run(self):
        if Presence is None:
            logger.warning("Discord Rich Presence disabled: pypresence is not installed.")
            self.status_signal.emit("unavailable")
            return
        if not self.application_id:
            logger.info("Discord Rich Presence disabled: no Discord Application ID configured.")
            self.status_signal.emit("unconfigured")
            return

        while self.running:
            try:
                self._rpc = Presence(self.application_id)
                self._rpc.connect()
                logger.info("Discord Rich Presence connected.")
                self.status_signal.emit("connected")

                last_payload = None
                while self.running:
                    bpm, source = self._snapshot()
                    if bpm is not None:
                        source_name = SOURCE_NAMES.get(source, source)
                        payload = (bpm, source_name)
                        if payload != last_payload:
                            update_args = {
                                "details": f"Heart Rate: {bpm} BPM",
                                "state": source_name,
                                "large_image": "rich-presence-heart-1024",
                                "large_text": "LucyHR",
                            }
                            if StatusDisplayType is not None:
                                update_args["status_display_type"] = StatusDisplayType.DETAILS
                            self._rpc.update(**update_args)
                            last_payload = payload
                            logger.info("Discord Rich Presence updated: %s BPM (%s)", bpm, source_name)
                    elif last_payload is not None:
                        self._rpc.clear()
                        last_payload = None
                        logger.info("Discord Rich Presence cleared because heart-rate streaming stopped.")
                    # Wait for the normal Discord cadence, but wake immediately if
                    # heart-rate streaming starts/stops. This gives a fast first presence
                    # update without sending every individual BPM change to Discord.
                    self._presence_event.wait(DISCORD_UPDATE_INTERVAL_SECONDS)
                    self._presence_event.clear()

            except Exception as e:
                logger.info("Discord Rich Presence unavailable: %s", e)
                self.status_signal.emit("disconnected")
                self._close_rpc(clear=False)
                for _ in range(DISCORD_RETRY_INTERVAL_SECONDS * 10):
                    if not self.running:
                        break
                    time.sleep(0.1)
            finally:
                self._close_rpc(clear=self.running is False)

    def _close_rpc(self, clear: bool):
        rpc = self._rpc
        self._rpc = None
        if rpc is None:
            return
        if clear:
            try:
                rpc.clear()
            except Exception:
                pass
        try:
            rpc.close()
        except Exception:
            pass



# -----------------------
# Settings dialog
# -----------------------
class NoScrollComboBox(QComboBox):
    """Lets the page scroll instead of silently changing the value under the mouse."""
    def wheelEvent(self, event):
        event.ignore()


class RowTable(QTableWidget):
    """Table of editing widgets that grows with its rows; the settings page does the scrolling."""
    def __init__(self, headers, stretch):
        super().__init__(0, len(headers))
        self.setHorizontalHeaderLabels(headers)
        self.verticalHeader().hide()
        self.setSelectionMode(QTableWidget.NoSelection)
        self.setFocusPolicy(Qt.NoFocus)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        for column in range(len(headers)):
            self.horizontalHeader().setSectionResizeMode(
                column, QHeaderView.Stretch if column in stretch else QHeaderView.ResizeToContents)

    def wheelEvent(self, event):
        event.ignore()

    def append(self, widgets):
        row = self.rowCount()
        self.insertRow(row)
        for column, widget in enumerate(widgets):
            if widget is not None:
                self.setCellWidget(row, column, widget)
        self.setRowHeight(row, max(w.sizeHint().height() for w in widgets if w is not None) + 4)
        self.fit()
        return row

    def remove_button(self):
        button = QPushButton("✕")
        button.setToolTip("Remove")
        button.setFixedWidth(34)
        button.clicked.connect(lambda: self._remove(button))
        return button

    def _remove(self, button):
        for row in range(self.rowCount()):
            if self.cellWidget(row, self.columnCount() - 1) is button:
                self.removeRow(row)
                self.fit()
                return

    def clear_rows(self):
        self.setRowCount(0)
        self.fit()

    def fit(self):
        self.setFixedHeight(self.horizontalHeader().sizeHint().height() + self.verticalHeader().length()
                            + 2 * self.frameWidth() + 2)


class OutputTable(RowTable):
    """What LucyHR sends to VRChat: value, type and parameter name."""
    def __init__(self):
        super().__init__(["Value", "Type", "Name", ""], stretch=(2,))
        self.source = "polar"

    def load(self, profile, source):
        self.clear_rows()
        self.source = source
        for row in profile:
            self.add(row)

    def add(self, row=None):
        if row is None:
            used = {r["value"] for r in self.rows()}
            value = next((v for v in OUTPUT_VALUES if value_available(v, self.source) and v not in used), "bpm")
            kind, name = next(iter(OUTPUT_VALUES[value][1].items()))
            row = {"value": value, "type": kind, "name": name}
        value_box, type_box, name_edit = NoScrollComboBox(), NoScrollComboBox(), QLineEdit()
        for value, (label, _) in OUTPUT_VALUES.items():
            if value_available(value, self.source):
                value_box.addItem(label, value)
        value_box.setToolTip("Connected is on while heart rate is coming in.\n"
                             "Beats are only needed if your avatar asset asks for them: blip turns on briefly "
                             "each beat (isHRBeat), flip changes once each beat (HeartBeatToggle).")
        value_box.setCurrentIndex(value_box.findData(row["value"]))

        def suggested():
            return OUTPUT_VALUES[value_box.currentData()][1].get(type_box.currentData(), "")

        def refresh_types():
            type_box.blockSignals(True)
            type_box.clear()
            for kind in OUTPUT_VALUES[value_box.currentData()][1]:
                type_box.addItem(OUTPUT_TYPES[kind], kind)
            type_box.setEnabled(type_box.count() > 1)
            type_box.blockSignals(False)
            refresh_name()

        def refresh_name():
            # Follow the suggestion until the user types a name of their own.
            if name_edit.text().strip() in ("", name_edit.placeholderText()):
                name_edit.setText(suggested())
            name_edit.setPlaceholderText(suggested())

        refresh_types()
        type_box.setCurrentIndex(max(0, type_box.findData(row["type"])))
        name_edit.setPlaceholderText(suggested())
        name_edit.setText(short_address(row["name"].strip()))
        value_box.currentIndexChanged.connect(refresh_types)
        type_box.currentIndexChanged.connect(refresh_name)
        self.append([value_box, type_box, name_edit, self.remove_button()])

    def rows(self):
        return [{"value": self.cellWidget(row, 0).currentData(), "type": self.cellWidget(row, 1).currentData(),
                 "name": self.cellWidget(row, 2).text().strip()} for row in range(self.rowCount())]


class RelayTable(RowTable):
    """What the OSC router accepts, and what each address is forwarded as."""
    ROLES = {"hr": "Heart rate", "connected": "Connected", "extra": "Extra"}
    EXPECTED = {"hr": "Int / Float", "connected": "Bool", "extra": "Any"}

    def __init__(self, seen_types):
        super().__init__(["Role", "Incoming name", "Type", "Forward", "Forward as", ""], stretch=(1, 4))
        self.seen_types = seen_types
        self.roles = []
        self.override = self.relay = True

    def _remove(self, button):
        for row in range(self.rowCount()):
            if self.cellWidget(row, 5) is button:
                del self.roles[row]
                break
        super()._remove(button)

    def add(self, role, path="", mapping=None):
        mapping = mapping or {"name": path, "enabled": True}
        role_label, type_label = QLabel(f" {self.ROLES[role]} "), QLabel()
        incoming = QLineEdit(short_address(path))
        if role == "connected":
            incoming.setPlaceholderText("Optional")
        forward = QCheckBox()
        forward.setChecked(mapping["enabled"])
        outgoing = QLineEdit()
        if expand_address(mapping["name"]) != path:
            outgoing.setText(short_address(mapping["name"]))

        def refresh():
            address = expand_address(incoming.text())
            type_label.setText(f" {self.seen_types.get(address, self.EXPECTED[role])} ")
            outgoing.setPlaceholderText(incoming.text().strip())

        incoming.textChanged.connect(refresh)
        refresh()
        type_label.setToolTip("OSC messages carry their own type, so this is detected, not chosen.")
        forward.toggled.connect(outgoing.setEnabled)
        outgoing.setEnabled(forward.isChecked())
        self.roles.append(role)
        self.append([role_label, incoming, type_label, forward, outgoing,
                     self.remove_button() if role == "extra" else None])

    def set_mode(self, relay, override):
        self.relay, self.override = relay, override
        self.setColumnHidden(3, not relay)
        self.setColumnHidden(4, not (relay and override))

    def rows(self):
        """Return [(role, incoming address, {"name", "enabled"})]; a blank new name keeps the original."""
        result = []
        for row, role in enumerate(self.roles):
            path = expand_address(self.cellWidget(row, 1).text())
            name = expand_address(self.cellWidget(row, 4).text()) if self.override else ""
            result.append((role, path, {"name": name or path, "enabled": self.cellWidget(row, 3).isChecked()}))
        return result


class SettingsDialog(QDialog):
    def __init__(self, parent, cfg: dict, seen_types=None):
        super().__init__(parent)
        self.setWindowTitle("LucyHR Settings")
        self.resize(740, 680)
        self.cfg = copy.deepcopy(cfg)
        self.ble_device_forgotten = False
        self._profiles = copy.deepcopy(cfg.get("osc_output_profiles", DEFAULT_CONFIG["osc_output_profiles"]))
        self._profile_source = self.cfg.get("source", "polar")

        form = QFormLayout()

        self.source_combo = QComboBox()
        self.source_combo.addItem("Bluetooth heart rate monitor (BLE)", "polar")
        self.source_combo.addItem("Pulsoid (WebSocket)", "pulsoid")
        self.source_combo.addItem("OSC Input / Relay (HeartOSC, etc.)", "osc_input")
        self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(self.cfg.get("source"))))

        self.forget_device = QPushButton()
        self.forget_device.setToolTip("Forget this monitor and search for any nearby monitor on the next connection.")
        self.forget_device.clicked.connect(self._forget_ble_device)
        self._refresh_ble_device()

        self.pulsoid_token = QLineEdit()
        self.pulsoid_token.setPlaceholderText("Pulsoid access token (data:heart_rate:read)")
        self.pulsoid_token.setText(self.cfg.get("pulsoid_token", ""))
        self.pulsoid_token.setEchoMode(QLineEdit.Password)

        self.osc_host = QLineEdit()
        self.osc_host.setText(self.cfg.get("osc_host", "127.0.0.1"))

        self.osc_ports = QLineEdit()
        ports = self.cfg.get("osc_ports", [9000])
        ports_str = ",".join(str(p) for p in ports) if isinstance(ports, list) else str(ports)
        self.osc_ports.setText(ports_str)
        self.osc_ports.setPlaceholderText("9000  (or 9000,9001,9002)")

        self.osc_input_host = QLineEdit(self.cfg.get("osc_input_host", "0.0.0.0"))
        self.osc_input_host.setToolTip("0.0.0.0 listens on all IPv4 interfaces; 127.0.0.1 is local-only.")
        self.osc_input_port = QSpinBox()
        self.osc_input_port.setRange(1, 65535)
        self.osc_input_port.setValue(self.cfg.get("osc_input_port", OSC_INPUT_DEFAULT_PORT))
        self.osc_input_sender = QLineEdit(self.cfg.get("osc_input_sender", ""))
        self.osc_input_sender.setPlaceholderText("Optional: phone IP (e.g. 192.168.1.20)")
        self.osc_input_sender.setToolTip("Restrict input to this IPv4 address; blank accepts the first valid sender until timeout.")
        self.osc_input_relay = QCheckBox("Forward incoming OSC parameters")
        self.osc_input_relay.setChecked(self.cfg.get("osc_input_relay", True))
        self.osc_input_hint = QLabel("Point the phone at this computer's LAN IP and the listen port.\n"
                                     "Use a different port for VRChat output (normally 9000).\n"
                                     "Allow inbound UDP on trusted networks only.")

        self.pulsoid_receiving = QLabel("heart_rate (Int)")
        self.pulsoid_receiving.setToolTip("Pulsoid's format is fixed: heart rate is the only reading it sends.")

        # OSC router: what comes in, and what it is forwarded as.
        mappings = self.cfg.get("osc_relay_mappings", {})
        self.relay_group = QGroupBox("Receiving")
        relay_layout = QVBoxLayout(self.relay_group)
        self.relay_table = RelayTable(seen_types or {})
        hr_path = self.cfg.get("osc_input_hr_path", OSC_INPUT_HR_PATH)
        connected_path = self.cfg.get("osc_input_connected_path", OSC_INPUT_CONNECTED_PATH)
        self.relay_table.add("hr", hr_path, mappings.get(hr_path))
        self.relay_table.add("connected", connected_path, mappings.get(connected_path))
        for path in self.cfg.get("osc_input_extra_paths", OSC_INPUT_EXTRA_PATHS):
            self.relay_table.add("extra", path, mappings.get(path))
        self.relay_override = QCheckBox("Override names")
        self.relay_override.setToolTip("Forward parameters to VRChat under different names.")
        self.relay_override.setChecked(any(path != expand_address(mapping["name"]) for path, mapping in
                                           ((p, mappings[p]) for p in relay_inputs(self.cfg) if p in mappings)))
        add_address = QPushButton("+ Add address")
        add_address.clicked.connect(lambda: self.relay_table.add("extra"))
        relay_options = QHBoxLayout()
        relay_options.addWidget(self.osc_input_relay)
        relay_options.addWidget(self.relay_override)
        relay_options.addStretch(1)
        relay_options.addWidget(add_address)
        relay_layout.addWidget(self.relay_table)
        relay_layout.addLayout(relay_options)
        self.osc_input_relay.toggled.connect(self._update_relay_columns)
        self.relay_override.toggled.connect(self._update_relay_columns)
        self._update_relay_columns()

        # Everything LucyHR generates itself, for any source.
        self.output_group = QGroupBox()
        output_layout = QVBoxLayout(self.output_group)
        self.output_table = OutputTable()
        self.output_table.load(self._profiles[self._profile_source], self._profile_source)
        add_output = QPushButton("+ Add parameter")
        add_output.clicked.connect(lambda: self.output_table.add())
        self.output_preset = NoScrollComboBox()
        self.output_preset.addItem("Load a preset…")
        for key, (label, _) in OUTPUT_PRESETS.items():
            self.output_preset.addItem(label, key)
        self.output_preset.setToolTip("Replaces the list above with the names an avatar asset expects.")
        self.output_preset.activated.connect(self._load_preset)
        output_options = QHBoxLayout()
        output_options.addWidget(add_output)
        output_options.addStretch(1)
        output_options.addWidget(self.output_preset)
        output_hint = QLabel("Names are relative to /avatar/parameters/. Each data source remembers its own list.")
        output_layout.addWidget(self.output_table)
        output_layout.addLayout(output_options)
        output_layout.addWidget(output_hint)
        for group in (self.relay_group, self.output_group):
            group.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.zero_on_disconnect = QCheckBox("Send zero on disconnect or application exit")
        self.zero_on_disconnect.setChecked(cfg.get("zero_on_disconnect", True))
        self.zero_on_disconnect.setToolTip("Reset numbers to zero when a live stream ends. Connected and beats always turn off.")

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Dark", "dark")
        self.theme_combo.addItem("Light", "light")
        self.theme_combo.setCurrentIndex(0 if self.cfg.get("theme") == "dark" else 1)

        self.discord_rpc_enabled = QCheckBox("Share current heart rate on Discord")
        self.discord_rpc_enabled.setChecked(bool(self.cfg.get("discord_rpc_enabled", True)))

        self.discord_application_id = QLineEdit()
        self.discord_application_id.setText(self.cfg.get("discord_application_id", DEFAULT_DISCORD_APPLICATION_ID))
        self.discord_application_id.setPlaceholderText("Discord Application ID")
        self.reset_discord_id = QPushButton("Reset")
        self.reset_discord_id.setToolTip("Restore the default LucyHR Discord App ID.")
        self.reset_discord_id.clicked.connect(
            lambda: self.discord_application_id.setText(DEFAULT_DISCORD_APPLICATION_ID))
        discord_id_row = QHBoxLayout()
        discord_id_row.addWidget(self.discord_application_id)
        discord_id_row.addWidget(self.reset_discord_id)

        self.close_to_tray = QCheckBox("Close to tray")
        self.close_to_tray.setChecked(self.cfg.get("close_to_tray", True))
        self.close_to_tray.setToolTip("Closing the window keeps LucyHR running. Use Quit in the tray menu to exit.")
        self.minimize_to_tray = QCheckBox("Minimize to tray")
        self.minimize_to_tray.setChecked(self.cfg.get("minimize_to_tray", True))
        self.minimize_to_tray.setToolTip("On Wayland, some desktops do not tell apps when they are minimized.")

        self.csv_log_enabled = QCheckBox("Save heart rate to a CSV file each run")
        self.csv_log_enabled.setChecked(self.cfg.get("csv_log_enabled", False))
        self.csv_log_enabled.setToolTip(str(CSV_DIR))
        self.csv_retention = QComboBox()
        for days in CSV_RETENTION_DAYS:
            self.csv_retention.addItem(f"{days} days" if days else "Never", days)
        self.csv_retention.setCurrentIndex(max(0, self.csv_retention.findData(self.cfg.get("csv_retention_days", 0))))
        self.csv_retention.setToolTip("Permanently deletes old CSV logs when you save settings, at startup, and daily.")

        form.addRow("Data source", self.source_combo)
        form.addRow("Saved monitor", self.forget_device)
        form.addRow("Pulsoid token", self.pulsoid_token)
        form.addRow("Receiving", self.pulsoid_receiving)
        form.addRow("OSC output host", self.osc_host)
        form.addRow("OSC output port(s)", self.osc_ports)
        form.addRow("OSC listen address", self.osc_input_host)
        form.addRow("OSC listen port", self.osc_input_port)
        form.addRow("Allowed sender IP", self.osc_input_sender)
        form.addRow(self.osc_input_hint)
        form.addRow(self.relay_group)
        form.addRow(self.output_group)
        form.addRow(self.zero_on_disconnect)
        self._form = form
        form.addRow("Theme", self.theme_combo)
        form.addRow("Discord", self.discord_rpc_enabled)
        form.addRow("Discord App ID", discord_id_row)
        form.addRow("Window", self.close_to_tray)
        form.addRow("", self.minimize_to_tray)
        form.addRow("CSV logging", self.csv_log_enabled)
        form.addRow("Delete CSV logs older than", self.csv_retention)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)

        content = QWidget()
        content.setLayout(form)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        layout = QVBoxLayout(self)
        layout.addWidget(scroll)
        layout.addWidget(buttons)

        self.source_combo.currentIndexChanged.connect(self._update_enabled)
        self.discord_rpc_enabled.toggled.connect(self._update_enabled)
        self._update_enabled()

    def _refresh_ble_device(self):
        address = self.cfg.get("ble_device_address", "")
        name = self.cfg.get("ble_device_name", "") or address
        self.forget_device.setText(f"Forget {name}" if address else "None (auto-detect)")
        self.forget_device.setEnabled(bool(address))

    def _forget_ble_device(self):
        self.ble_device_forgotten = True
        self.cfg["ble_device_address"] = self.cfg["ble_device_name"] = ""
        self._refresh_ble_device()

    def _store_output_profile(self):
        self._profiles[self._profile_source] = self.output_table.rows()

    def _forwarded_addresses(self):
        if not self.osc_input_relay.isChecked():
            return set()
        return {mapping["name"] for _, path, mapping in self.relay_table.rows() if path and mapping["enabled"]}

    def _load_preset(self, index):
        preset = self.output_preset.itemData(index)
        self.output_preset.setCurrentIndex(0)
        if preset is None:
            return
        source = self._profile_source
        taken = self._forwarded_addresses() if source == "osc_input" else ()
        self.output_table.load(preset_profile(preset, source, taken), source)

    def _update_relay_columns(self):
        relay = self.osc_input_relay.isChecked()
        self.relay_override.setEnabled(relay)
        self.relay_table.set_mode(relay, self.relay_override.isChecked())

    def _update_enabled(self):
        src = self.source_combo.currentData()
        if src != self._profile_source:
            self._store_output_profile()
            self._profile_source = src
            self.output_table.load(self._profiles[src], src)
        self.output_group.setTitle("Also send to VRChat" if src == "osc_input" else "Send to VRChat")
        for widget in (self.pulsoid_token, self.pulsoid_receiving):
            self._form.setRowVisible(widget, src == "pulsoid")
        self._form.setRowVisible(self.forget_device, src == "polar")
        for widget in (self.osc_input_host, self.osc_input_port, self.osc_input_sender,
                       self.osc_input_hint, self.relay_group):
            self._form.setRowVisible(widget, src == "osc_input")
        self.discord_application_id.setEnabled(self.discord_rpc_enabled.isChecked())
        self.reset_discord_id.setEnabled(self.discord_rpc_enabled.isChecked())
        # Keep the scrollable settings window at its current size.

    def _validate_and_accept(self):
        try:
            cfg = self.get_config()
            validate_output_config(cfg)
            if cfg["source"] == "osc_input":
                validate_osc_input_config(cfg)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid settings", str(exc))
            return
        self.accept()

    def get_config(self) -> dict:
        self._store_output_profile()
        incoming = self.relay_table.rows()
        cfg = copy.deepcopy(self.cfg)
        cfg["osc_output_profiles"] = copy.deepcopy(self._profiles)
        cfg["osc_relay_mappings"] = {path: mapping for _, path, mapping in incoming if path}
        cfg["zero_on_disconnect"] = self.zero_on_disconnect.isChecked()
        cfg["source"] = self.source_combo.currentData()
        cfg["pulsoid_token"] = self.pulsoid_token.text().strip()
        cfg["osc_host"] = self.osc_host.text().strip() or "127.0.0.1"

        cfg["osc_ports"] = parse_output_ports(self.osc_ports.text().strip() or "9000")
        cfg["osc_input_host"] = self.osc_input_host.text().strip() or "0.0.0.0"
        cfg["osc_input_port"] = self.osc_input_port.value()
        cfg["osc_input_sender"] = self.osc_input_sender.text().strip()
        cfg["osc_input_hr_path"] = incoming[0][1]
        cfg["osc_input_connected_path"] = incoming[1][1]
        cfg["osc_input_extra_paths"] = list(dict.fromkeys(
            path for role, path, _ in incoming if role == "extra" and path))
        cfg["osc_input_relay"] = self.osc_input_relay.isChecked()

        cfg["theme"] = self.theme_combo.currentData()
        cfg["discord_rpc_enabled"] = self.discord_rpc_enabled.isChecked()
        cfg["discord_application_id"] = self.discord_application_id.text().strip() or DEFAULT_DISCORD_APPLICATION_ID
        cfg["close_to_tray"] = self.close_to_tray.isChecked()
        cfg["minimize_to_tray"] = self.minimize_to_tray.isChecked()
        cfg["csv_log_enabled"] = self.csv_log_enabled.isChecked()
        cfg["csv_retention_days"] = self.csv_retention.currentData()
        return cfg


# -----------------------
# Main Window
# -----------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"LucyHR {APP_VERSION} - HR to OSC")
        self.setWindowIcon(QIcon(str(resource_path("lucyhr.png"))))
        self.resize(900, 600)

        self.cfg = load_config()
        logger.info("LucyHR started.")

        # Theme
        self.dark_mode = (self.cfg.get("theme") == "dark")

        # OSC clients
        self.osc_clients = []
        self._build_osc_clients()

        # Worker state
        self.worker = None
        self.current_source = self.cfg.get("source", "polar")

        # Discord Rich Presence runs independently from BLE/WebSocket I/O.
        self.discord_worker = None

        # HR / watchdog state
        self.last_hr_time = None
        self.last_hr_value = None
        self.battery_level = None
        self.extremes = RollingExtremes(EXTREMES_FILE)
        self.csv_log = CsvLog(CSV_DIR)
        self._cull_csv_logs()
        self._output_dirty = False
        self._last_relay_connected = None
        self.osc_seen_types = {}  # incoming address -> type name, shown in settings
        self._beat_pulse = False
        self._beat_toggle = False
        self._last_rr = None  # (ms, monotonic time)
        self.beat_timer = QTimer()
        self.beat_timer.setSingleShot(True)
        self.beat_timer.setTimerType(Qt.PreciseTimer)
        self.beat_timer.timeout.connect(self._beat)
        self.reconnect_timeout = 30
        self.reconnecting = False
        self._reconnect_scheduled = False
        self._reconnect_generation = 0
        self._shutdown_started = False
        self.reconnect_delay_seconds = 5
        self.reconnect_max_seconds = 180
        self.reconnect_started_at = None

        # reconnect cooldown bookkeeping
        self.last_reconnect_attempt_at = None

        self._start_discord_presence()

        # BLE discovery metadata. We deliberately do not run extra scans while connected;
        # concurrent discovery was a likely source of BlueZ/D-Bus churn.
        self.discovery_rssi = None
        self._choosing_device = False

        # Tray state
        self.tray_icon = None
        self.tray_active_icon = QIcon(str(resource_path("lucyhr-tray-active.png")))
        self.tray_inactive_icon = QIcon(str(resource_path("lucyhr-tray-inactive.png")))
        self.tray_show_hide_action = None
        self.tray_connect_action = None
        self._last_status_text = "Idle"
        self._tray_streaming = False

        # Graph live-follow behavior
        self.window_seconds = 30 * 60
        self.follow_live = True
        self.last_user_interaction = None
        self.snap_back_seconds = 30
        self._programmatic_range_change = False

        # Buttons (top row)
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.clicked.connect(self.on_connect_clicked)

        self.settings_btn = QPushButton("⚙ Settings")
        self.settings_btn.clicked.connect(self.open_settings)

        self.open_logs_btn = QPushButton("📂 Open Logs")
        self.open_logs_btn.setToolTip(str(LOG_DIR))
        self.open_logs_btn.clicked.connect(self.open_log_dir)

        top_row = QHBoxLayout()
        top_row.addWidget(self.connect_btn)
        top_row.addStretch(1)
        top_row.addWidget(self.settings_btn)
        top_row.addWidget(self.open_logs_btn)

        # Live button (same row as HR, right aligned)
        self.live_btn = QPushButton("🔴 Live")
        self.live_btn.setToolTip("Snap back to live tracking")
        self.live_btn.clicked.connect(self.snap_to_live)

        # Status
        self.status_label = QLabel("Status: Idle")

        # Heart rate label
        self.hr_label = QLabel("Heart Rate: -- bpm")
        self.hr_label.setAlignment(Qt.AlignLeft)
        self.hr_label.setStyleSheet("font-size: 24px; font-weight: bold;")

        # Battery level, shown only while a BLE monitor reports one
        self.battery_label = QLabel()
        self.battery_label.hide()

        # Rolling 24-hour high / low
        self.high_label = QLabel()
        self.low_label = QLabel()

        status_row = QHBoxLayout()
        status_row.addWidget(self.status_label)
        status_row.addSpacing(6)
        status_row.addWidget(self.battery_label)
        status_row.addStretch(1)

        left_column = QVBoxLayout()
        left_column.addLayout(status_row)
        left_column.addWidget(self.hr_label)
        left_column.addStretch(1)

        right_column = QVBoxLayout()
        right_column.setSpacing(2)
        for widget in (self.high_label, self.low_label, self.live_btn):
            right_column.addWidget(widget, 0, Qt.AlignRight)

        info_row = QHBoxLayout()
        info_row.addLayout(left_column, 1)
        info_row.addLayout(right_column)

        # Graph
        time_axis = TimeAxis(orientation="bottom")
        self.viewbox = LiveViewBox(on_user_interaction=self.on_user_interaction)
        self.plot = pg.PlotWidget(viewBox=self.viewbox, axisItems={"bottom": time_axis})
        self.plot.showGrid(x=True, y=True)
        self.plot.setLabel("left", "BPM")
        self.plot.setLabel("bottom", "Time (HH:MM:SS)")
        self.viewbox.setMouseEnabled(x=True, y=False)

        self.x_data = []
        self.y_data = []
        self.curve = self.plot.plot([], [], pen=pg.mkPen(width=2))

        layout = QVBoxLayout()
        layout.addLayout(top_row)
        layout.addLayout(info_row)
        layout.addWidget(self.plot, 1)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.apply_theme()
        self.update_live_button()
        self._refresh_extremes()
        self._setup_tray()

        # Timers
        self.watchdog = QTimer()
        self.watchdog.timeout.connect(self.check_heartbeat_timeout)
        self.watchdog.start(5000)

        self.heartbeat_timer = QTimer()
        self.heartbeat_timer.timeout.connect(self.log_heartbeat_status)
        self.heartbeat_timer.timeout.connect(self._refresh_extremes)
        self.heartbeat_timer.timeout.connect(self.extremes.save)
        self.heartbeat_timer.start(60000)

        # The app can stay in the tray for weeks, so startup alone isn't enough.
        self.csv_cull_timer = QTimer()
        self.csv_cull_timer.timeout.connect(self._cull_csv_logs)
        self.csv_cull_timer.start(24 * 60 * 60 * 1000)

        self.snapback_timer = QTimer()
        self.snapback_timer.timeout.connect(self.check_snapback)
        self.snapback_timer.start(1000)

        self.tray_state_timer = QTimer()
        self.tray_state_timer.timeout.connect(self._refresh_tray_state)
        self.tray_state_timer.start(1000)
        self._refresh_tray_state()

    # ---------------------------
    # Discord Rich Presence
    # ---------------------------
    def _start_discord_presence(self):
        self._stop_discord_presence()
        if not self.cfg.get("discord_rpc_enabled", True):
            logger.info("Discord Rich Presence disabled in settings.")
            return
        application_id = self.cfg.get("discord_application_id", "").strip()
        if not application_id:
            logger.info("Discord Rich Presence enabled but no Application ID is configured.")
            return
        self.discord_worker = DiscordPresenceWorker(application_id)
        self.discord_worker.status_signal.connect(self._on_discord_status)
        if self.last_hr_time is not None and self.last_hr_value is not None:
            self.discord_worker.set_heart_rate(self.last_hr_value, self.current_source)
        self.discord_worker.start()

    def _stop_discord_presence(self):
        worker = getattr(self, "discord_worker", None)
        if worker is None:
            return
        worker.stop()
        if not worker.wait(3000):
            logger.warning("Discord Rich Presence worker did not stop within 3 seconds.")
        self.discord_worker = None

    @Slot(str)
    def _on_discord_status(self, status: str):
        logger.info("Discord Rich Presence status: %s", status)

    # ---------------------------
    # Tray
    # ---------------------------
    def _setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            logger.warning("No system tray is available; tray controls disabled.")
            return

        self.tray_icon = QSystemTrayIcon(self)
        if not self.tray_inactive_icon.isNull():
            self.tray_icon.setIcon(self.tray_inactive_icon)
        else:
            logger.warning("Inactive tray icon asset was not found.")

        menu = QMenu(self)

        self.tray_show_hide_action = QAction("Hide LucyHR", self)
        self.tray_show_hide_action.triggered.connect(self.toggle_window_visibility)
        menu.addAction(self.tray_show_hide_action)

        self.tray_connect_action = QAction("Connect", self)
        self.tray_connect_action.triggered.connect(self.on_connect_clicked)
        menu.addAction(self.tray_connect_action)

        menu.addSeparator()
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.quit_application)
        menu.addAction(quit_action)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.setToolTip("LucyHR — Idle")
        self.tray_icon.show()
        logger.info("System tray icon initialized.")

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_window_visibility()

    def toggle_window_visibility(self):
        if self.isVisible():
            self.hide_to_tray()
        else:
            self.show_window()

    def _update_tray_menu_text(self):
        if self.tray_show_hide_action is not None:
            self.tray_show_hide_action.setText("Hide LucyHR" if self.isVisible() else "Show LucyHR")

    def _is_streaming(self) -> bool:
        return (
            self.last_hr_time is not None
            and (time.time() - self.last_hr_time) <= STREAMING_ICON_TIMEOUT_SECONDS
        )

    def _refresh_tray_state(self):
        if self.tray_icon is None:
            return

        streaming = self._is_streaming()
        if streaming != self._tray_streaming:
            self._tray_streaming = streaming
            icon = self.tray_active_icon if streaming else self.tray_inactive_icon
            if not icon.isNull():
                self.tray_icon.setIcon(icon)

        if streaming and self.last_hr_value is not None:
            tooltip = f"LucyHR — Streaming • {self.last_hr_value} bpm"
        else:
            tooltip = f"LucyHR — {self._last_status_text}"
        self.tray_icon.setToolTip(tooltip)

        if self.tray_connect_action is not None:
            if self.current_source == "osc_input":
                listening = isinstance(self.worker, OscInputWorker) and self.worker.isRunning()
                self.tray_connect_action.setEnabled(True)
                self.tray_connect_action.setText("Stop listening" if listening else "Start listening")
            else:
                self.tray_connect_action.setEnabled(not streaming)
                self.tray_connect_action.setText("Reconnect" if self.worker else "Connect")

        self._update_tray_menu_text()

    def show_window(self):
        if self.isVisible() and not self.isMinimized():
            self.raise_()
            self.activateWindow()
            return
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._update_tray_menu_text()

    def hide_to_tray(self):
        if self.tray_icon is not None:
            self.hide()
        else:
            # Keep --minimized useful on desktops without a tray implementation.
            self.showMinimized()
        self._update_tray_menu_text()

    def _can_hide_to_tray(self):
        # Checked each time: without a visible tray icon there is no obvious way back.
        return (self.tray_icon is not None and not self._shutdown_started
                and QSystemTrayIcon.isSystemTrayAvailable())

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and self.isMinimized()
                and self.cfg.get("minimize_to_tray", True)
                and QApplication.activeModalWidget() is None and self._can_hide_to_tray()):
            # Hide after the window system has finished handling the minimize.
            QTimer.singleShot(0, self._hide_if_minimized)

    def _hide_if_minimized(self):
        if self.isMinimized() and self._can_hide_to_tray():
            self.hide_to_tray()

    def request_connect(self):
        # A waiting OSC receiver is already connected in the automation sense.
        if isinstance(self.worker, OscInputWorker) and self.worker.isRunning():
            logger.info("Connect command ignored: OSC receiver is already listening.")
            return
        # Idempotent command semantics for automation: already connected/connecting is success.
        if self._is_streaming():
            logger.info("Connect command ignored: LucyHR is already streaming.")
            return
        if self.reconnecting or self._reconnect_scheduled:
            logger.info("Connect command ignored: reconnect is already in progress.")
            return
        if self.worker is not None and not self.connect_btn.isEnabled():
            logger.info("Connect command ignored: connection attempt is already in progress.")
            return
        self.on_connect_clicked()

    def apply_commands(self, commands):
        for command in commands:
            if command == "connect":
                self.request_connect()
            elif command == "minimized":
                self.hide_to_tray()
            elif command == "show":
                self.show_window()
            elif command == "quit":
                self.quit_application()
                break

    def quit_application(self):
        logger.info("Quit requested from tray.")
        self.shutdown()
        QApplication.instance().quit()

    def shutdown(self):
        if getattr(self, "_shutdown_started", False):
            return
        self._shutdown_started = True
        logger.info("LucyHR shutting down.")
        self._reset_reconnect_state()
        for timer_name in ("watchdog", "heartbeat_timer", "snapback_timer", "tray_state_timer", "csv_cull_timer"):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                timer.stop()
        self._clear_live_heart_rate()
        self.stop_worker()
        self.csv_log.close()
        self.extremes.save()
        self._stop_discord_presence()
        for client in self.osc_clients:
            client.close()
        self.osc_clients = []
        if self.tray_icon is not None:
            self.tray_icon.hide()

    # ---------------------------
    # Live button state
    # ---------------------------
    def update_live_button(self):
        self.live_btn.setText("🔴 Live" if self.follow_live else "🟡 Live")

    # ---------------------------
    # Config / Settings
    # ---------------------------
    def _make_osc_clients(self, cfg):
        clients = []
        try:
            for port in parse_output_ports(cfg.get("osc_ports", [9000])):
                clients.append(SimpleUDPClient(cfg.get("osc_host", "127.0.0.1"), port))
        except Exception:
            for client in clients:
                client.close()
            raise
        return clients

    def _replace_osc_clients(self, clients):
        old_clients, self.osc_clients = self.osc_clients, clients
        for client in old_clients:
            client.close()
        logger.info("OSC target: %s:%s", self.cfg["osc_host"], self.cfg["osc_ports"])

    def _build_osc_clients(self):
        try:
            self._replace_osc_clients(self._make_osc_clients(self.cfg))
        except Exception as exc:
            logger.error("Unable to configure OSC output: %s", exc)

    def _source_settings_changed(self, new_cfg):
        source = new_cfg["source"]
        if source != self.cfg["source"]:
            return True
        keys = ()
        if source == "polar":
            keys = ("ble_device_address",)
        elif source == "pulsoid":
            keys = ("pulsoid_token",)
        elif source == "osc_input":
            keys = ("osc_input_host", "osc_input_port", "osc_input_sender",
                    "osc_input_hr_path", "osc_input_connected_path", "osc_input_extra_paths",
                    "osc_input_relay", "osc_host", "osc_ports")
        if source == "osc_input" and relay_routes(self.cfg) != relay_routes(new_cfg):
            return True
        return any(self.cfg.get(key) != new_cfg.get(key) for key in keys)

    def open_settings(self):
        dlg = SettingsDialog(self, self.cfg, self.osc_seen_types)
        if dlg.exec() != QDialog.Accepted:
            return
        new_cfg = dlg.get_config()
        if not dlg.ble_device_forgotten:
            # A monitor may have connected and been saved while the dialog was open.
            for key in ("ble_device_address", "ble_device_name"):
                new_cfg[key] = self.cfg.get(key, "")
        try:
            clients = self._make_osc_clients(new_cfg)
        except Exception as exc:
            QMessageBox.warning(self, "OSC output", f"Unable to configure output: {exc}")
            return

        source_changed = self._source_settings_changed(new_cfg)
        was_active = ((self.worker is not None and self.worker.isRunning())
                      or self.reconnecting or self._reconnect_scheduled)
        discord_changed = any(new_cfg.get(key) != self.cfg.get(key)
                              for key in ("discord_rpc_enabled", "discord_application_id"))
        if source_changed:
            self._reset_reconnect_state()
            if not self.stop_worker():
                for client in clients:
                    client.close()
                QMessageBox.warning(self, "Source", "Previous source is still stopping. Please try again.")
                return

        routing_changed = (output_rows(self.cfg, self.current_source) != output_rows(new_cfg, new_cfg["source"])
                           or any(self.cfg.get(k) != new_cfg.get(k) for k in ("osc_host", "osc_ports")))
        if routing_changed and not source_changed:
            self._reset_osc_output()
        self.cfg = new_cfg
        save_config(self.cfg)
        self.csv_log.failed = False
        if not self.cfg["csv_log_enabled"]:
            self.csv_log.close()
        self._cull_csv_logs()
        self.dark_mode = self.cfg.get("theme") == "dark"
        self.apply_theme()
        self._replace_osc_clients(clients)
        self.current_source = self.cfg["source"]
        if routing_changed and not source_changed and self.last_hr_value is not None:
            self.send_heart_rate_osc(self.last_hr_value)
        if discord_changed:
            self._start_discord_presence()
        if source_changed:
            self._last_status_text = "Idle"
            self.status_label.setText(f"Status: Idle (source: {SOURCE_NAMES[self.current_source]})")
            self._set_connect_button("Connect", True)
            if was_active:
                self.start_worker()
        self._refresh_tray_state()
        logger.info("Settings saved. Source: %s", self.current_source)

    # ---------------------------
    # Helpers: reconnect cycle
    # ---------------------------
    def _reset_reconnect_state(self):
        self._reconnect_generation += 1
        self.reconnecting = False
        self._reconnect_scheduled = False
        self.reconnect_started_at = None
        self.last_reconnect_attempt_at = None

    def _schedule_reconnect(self, delay_ms, callback):
        generation = self._reconnect_generation
        def run_if_current():
            if (generation == self._reconnect_generation and self.reconnecting
                    and not self._shutdown_started):
                callback()
        QTimer.singleShot(delay_ms, run_if_current)

    def _enter_reconnect_cycle(self):
        if not self.reconnect_started_at:
            self.reconnect_started_at = time.time()
            logger.info(f"Reconnect cycle started (max {self.reconnect_max_seconds}s).")

    def _reconnect_time_exceeded(self) -> bool:
        if not self.reconnect_started_at:
            return False
        return (time.time() - self.reconnect_started_at) >= self.reconnect_max_seconds

    def _set_connect_button(self, text: str, enabled: bool):
        """Update the Connect button immediately so Bluetooth work never feels like a dead click."""
        self.connect_btn.setText(text)
        self.connect_btn.setEnabled(enabled)

    def _exit_reconnect_cycle_to_idle(self, reason: str):
        self._reset_reconnect_state()
        self._clear_live_heart_rate()
        self._last_status_text = f"Idle ({reason})"
        self.status_label.setText(f"Status: Idle ({reason})")
        logger.warning(f"Reconnect cycle ended → Idle ({reason})")
        self._set_connect_button("Connect", True)

        self.stop_worker()

    def _can_attempt_reconnect_now(self) -> bool:
        if self.last_reconnect_attempt_at is None:
            return True
        return (time.time() - self.last_reconnect_attempt_at) >= RECONNECT_COOLDOWN_SECONDS

    def _remaining_reconnect_cooldown(self) -> float:
        if self.last_reconnect_attempt_at is None:
            return 0.0
        rem = RECONNECT_COOLDOWN_SECONDS - (time.time() - self.last_reconnect_attempt_at)
        return rem if rem > 0 else 0.0

    # ---------------------------
    # Open logs dir
    # ---------------------------
    def open_log_dir(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_DIR)))

    # ---------------------------
    # Explore/live tracking
    # ---------------------------
    def on_user_interaction(self):
        if self._programmatic_range_change:
            return
        if self.follow_live:
            self.follow_live = False
            self.update_live_button()
            logger.info("Graph set to explore mode (live-follow paused).")
        self.last_user_interaction = time.time()

    def snap_to_live(self):
        self.follow_live = True
        self.last_user_interaction = None
        self.update_live_button()
        self.update_live_view()

    def check_snapback(self):
        if self.follow_live:
            return
        if not self.last_user_interaction:
            return
        if (time.time() - self.last_user_interaction) >= self.snap_back_seconds:
            logger.info("Snap-back timer triggered; returning to live-follow.")
            self.snap_to_live()

    def update_live_view(self):
        if not self.follow_live or not self.x_data:
            return
        now = self.x_data[-1]
        start = now - self.window_seconds
        self._programmatic_range_change = True
        try:
            self.plot.setXRange(start, now, padding=0.0)
        finally:
            self._programmatic_range_change = False

    # ---------------------------
    # Theme
    # ---------------------------
    def apply_theme(self):
        pink = "#ff4fd8"

        if self.dark_mode:
            self.setStyleSheet("""
                QWidget { background-color: #121212; color: #EAEAEA; }
                QPushButton { background-color: #2A2A2A; border: 1px solid #444; padding: 6px 10px; }
                QPushButton:hover { background-color: #333; }
            """)
            self.plot.setBackground("#121212")
            self.plot.getAxis("left").setPen(pg.mkPen("#EAEAEA"))
            self.plot.getAxis("bottom").setPen(pg.mkPen("#EAEAEA"))
            self.plot.getAxis("left").setTextPen(pg.mkPen("#EAEAEA"))
            self.plot.getAxis("bottom").setTextPen(pg.mkPen("#EAEAEA"))
        else:
            self.setStyleSheet("""
                QWidget { background-color: #FFFFFF; color: #111111; }
                QPushButton { background-color: #F0F0F0; border: 1px solid #CCC; padding: 6px 10px; }
                QPushButton:hover { background-color: #E6E6E6; }
            """)
            self.plot.setBackground("w")
            self.plot.getAxis("left").setPen(pg.mkPen("#111111"))
            self.plot.getAxis("bottom").setPen(pg.mkPen("#111111"))
            self.plot.getAxis("left").setTextPen(pg.mkPen("#111111"))
            self.plot.getAxis("bottom").setTextPen(pg.mkPen("#111111"))

        self.curve.setPen(pg.mkPen(pink, width=2))

    # ---------------------------
    # Worker start/stop
    # ---------------------------
    def _reset_osc_output(self):
        # Only reset a stream that actually emitted BPM; do not zero another app's
        # avatar when LucyHR was merely opened in Settings. Repeated loss is idempotent.
        self._stop_beats()
        if self._output_dirty:
            self._send_osc_messages(reset_messages(self.cfg, self.current_source))
        self._output_dirty = False

    def _clear_live_heart_rate(self):
        self._reset_osc_output()
        self.last_hr_time = None
        self.last_hr_value = None
        self.hr_label.setText("Heart Rate: -- bpm")
        if self.discord_worker is not None:
            self.discord_worker.clear_heart_rate()
        self._refresh_tray_state()

    def _set_battery_level(self, level):
        self.battery_level = level
        self.battery_label.setText("" if level is None else f"Battery level {level}%")
        self.battery_label.setVisible(level is not None)

    @Slot(int)
    def on_battery_update(self, level):
        if self._is_current_worker_signal():
            self._set_battery_level(level)

    def _refresh_extremes(self):
        for label, name, entry in zip((self.high_label, self.low_label), ("High", "Low"),
                                      self.extremes.current(time.time())):
            value = "--" if entry is None else (
                f"{entry[1]} BPM @ {datetime.fromtimestamp(entry[0]):%H:%M:%S}")
            label.setText(f"24HR {name}: {value}")

    def _cull_csv_logs(self):
        self.csv_log.cull(self.cfg.get("csv_retention_days", 0))

    def _is_current_worker_signal(self):
        sender = self.sender()
        return not self._shutdown_started and self.worker is not None and sender is self.worker

    def stop_worker(self):
        worker = self.worker
        if not worker:
            return True
        self._clear_live_heart_rate()
        self._set_battery_level(None)
        # All workers implement stop(); asyncio workers cancel their task, while
        # the UDP worker wakes at most 250 ms later and closes its socket.
        try:
            worker.stop()
            if not worker.wait(5000):
                logger.error("Worker did not stop within 5 seconds; refusing overlapping work.")
                return False
        except Exception:
            logger.exception("Error while stopping worker.")
            return False

        if self.worker is worker:
            if isinstance(worker, OscInputWorker):
                self._send_osc_input_connected(False)
            self.worker = None
            self._clear_live_heart_rate()
        return True

    def on_connect_clicked(self):
        if isinstance(self.worker, OscInputWorker) and self.worker.isRunning():
            self._reset_reconnect_state()
            if self.stop_worker():
                self._last_status_text = "Idle"
                self.status_label.setText("Status: Idle (OSC listener stopped)")
                self._set_connect_button("Connect", True)
                self._refresh_tray_state()
            return
        self._reset_reconnect_state()
        self.start_worker()

    def start_worker(self):
        if self._shutdown_started:
            return
        if self.worker and not self.stop_worker():
            self.status_label.setText("Status: Waiting for previous worker to stop…")
            self._set_connect_button("Connect", True)
            return

        src = self.cfg.get("source", "polar")
        self.current_source = src
        self._last_relay_connected = None
        self._clear_live_heart_rate()
        starting = "Reconnecting…" if self.reconnecting else ("Starting…" if src == "osc_input" else "Searching…")
        self._set_connect_button(starting, False)
        self._last_status_text = starting
        self.status_label.setText(f"Status: {starting}")

        if src == "polar":
            self.worker = BleWorker(self.cfg.get("ble_device_address", ""),
                                    self.cfg.get("ble_device_name", ""), self.reconnecting)
            self.worker.device_connected_signal.connect(self.on_ble_device_connected)
            self.worker.choose_device_signal.connect(self.on_choose_ble_device)
            self.worker.discovery_rssi_signal.connect(self.on_discovery_rssi)
            self.worker.battery_signal.connect(self.on_battery_update)
            self.worker.rr_signal.connect(self.on_rr_update)
        elif src == "pulsoid":
            self.worker = PulsoidWorker(token=self.cfg.get("pulsoid_token", ""))
        elif src == "osc_input":
            try:
                validate_osc_input_config(self.cfg)
            except ValueError as exc:
                self._handle_source_status(f"OSC settings error: {exc}")
                return
            self.worker = OscInputWorker(self.cfg)
            self.worker.relay_signal.connect(self.on_osc_relay)
            self.worker.stream_lost_signal.connect(self.on_osc_stream_lost)
            self.worker.connection_signal.connect(self.on_osc_input_connection)
        else:
            self._handle_source_status("Source error: unknown data source")
            return

        self.worker.heart_rate_signal.connect(self.on_hr_update)
        self.worker.status_signal.connect(self.on_status_update)
        self.worker.finished.connect(self.on_source_finished)
        self.worker.start()
        self._refresh_tray_state()
        logger.info("Worker started (source=%s).", src)

    @Slot()
    def on_source_finished(self):
        if not self._is_current_worker_signal() or self.worker is None:
            return
        if isinstance(self.worker, OscInputWorker):
            self._send_osc_input_connected(False)
        # finished is delivered to the GUI thread; wait for final thread cleanup
        # before dropping the last Python reference to the QThread.
        self.worker.wait()
        self.worker = None
        self._clear_live_heart_rate()
        self._set_battery_level(None)
        if self.reconnecting:
            if not self._reconnect_scheduled:
                self.reconnect()
            return
        self._set_connect_button("Connect", True)
        if self._last_status_text.lower().startswith(("connected.", "listening for osc", "starting source", "searching for", "connecting to")):
            self._last_status_text = "Idle (source stopped)"
            self.status_label.setText(f"Status: {self._last_status_text}")
        self._refresh_tray_state()

    def _remember_ble_device(self, address: str, name: str):
        if (address, name) == (self.cfg.get("ble_device_address"), self.cfg.get("ble_device_name")):
            return
        self.cfg["ble_device_address"] = address
        self.cfg["ble_device_name"] = name
        try:
            save_config(self.cfg)
        except OSError:
            logger.exception("Could not save the selected heart rate monitor.")

    @Slot(str, str)
    def on_ble_device_connected(self, address: str, name: str):
        if not self._is_current_worker_signal():
            return
        logger.info(f"BLE monitor connected: {name} ({address})")
        self._remember_ble_device(address, name)

    @Slot(object)
    def on_choose_ble_device(self, devices):
        if not self._is_current_worker_signal() or self._choosing_device:
            return
        self._reset_reconnect_state()
        self._handle_source_status("Choose a heart rate monitor")
        self._choosing_device = True
        try:
            choice = self._ask_for_ble_device(devices)
        finally:
            self._choosing_device = False
        # The dialog runs its own event loop, so the app may have moved on meanwhile.
        if self._shutdown_started or self.current_source != "polar":
            return
        if choice is None:
            if self.worker is None or not self.worker.isRunning():
                self._handle_source_status("Idle")
                self._set_connect_button("Connect", True)
            return
        self._remember_ble_device(*choice)
        self.start_worker()

    def _ask_for_ble_device(self, devices):
        """Return the chosen (address, name), or None if cancelled."""
        devices = sorted(devices, key=lambda device: device[2], reverse=True)
        labels = [f"{name} ({address}, {rssi} dBm)" for address, name, rssi in devices]
        saved = self.cfg.get("ble_device_name", "")
        prompt = (f"{saved} was not found. Choose another monitor:" if saved
                  else "Several heart rate monitors are nearby. Choose yours:")
        label, accepted = QInputDialog.getItem(self, "Heart rate monitor", prompt, labels, 0, False)
        if not accepted:
            return None
        address, name, _ = devices[labels.index(label)]
        return address, name

    @Slot(object)
    def on_discovery_rssi(self, rssi):
        if not self._is_current_worker_signal():
            return
        self.discovery_rssi = rssi if isinstance(rssi, int) else None
        if self.discovery_rssi is None:
            logger.info("BLE discovery RSSI: n/a")
        else:
            logger.info(f"BLE discovery RSSI: {self.discovery_rssi} dBm")

    # ---------------------------
    # HR updates
    # ---------------------------
    @Slot(int)
    def on_hr_update(self, bpm: int):
        if not self._is_current_worker_signal():
            return
        if bpm <= 0:
            self._clear_live_heart_rate()
            return
        if self.reconnecting:
            self._reset_reconnect_state()
            logger.info("Reconnected successfully (HR received).")

        first_hr = self.last_hr_time is None
        self.last_hr_time = time.time()
        self.last_hr_value = bpm

        self.hr_label.setText(f"Heart Rate: {bpm} bpm")

        now_ts = time.time()
        self.x_data.append(now_ts)
        self.y_data.append(bpm)
        self.curve.setData(self.x_data, self.y_data)

        self.extremes.add(now_ts, bpm)
        self._refresh_extremes()
        if self.cfg.get("csv_log_enabled", False):
            self.csv_log.write(now_ts, bpm, self.battery_level)

        logger.info(f"HR {bpm} bpm (source={self.current_source})")

        self.update_live_view()
        self.send_heart_rate_osc(bpm)
        if first_hr and self.current_source == "osc_input":
            self._send_osc_input_connected(True)
        if self.discord_worker is not None:
            self.discord_worker.set_heart_rate(bpm, self.current_source)
        self._refresh_tray_state()

    # ---------------------------
    # OSC
    # ---------------------------
    def _send_osc_messages(self, messages):
        for client in self.osc_clients:
            for path, value in messages:
                try:
                    client.send_message(path, value)
                except Exception as exc:
                    logger.error("Error sending OSC to %s: %s", path, exc)

    def send_heart_rate_osc(self, heart_rate: int):
        self._output_dirty = True
        self._send_osc_messages(bpm_messages(self.cfg, self.current_source, heart_rate, self.battery_level))
        self._start_beats()

    @Slot(int)
    def on_rr_update(self, rr_ms):
        if self._is_current_worker_signal():
            self._last_rr = (rr_ms, time.monotonic())

    def _start_beats(self):
        if not self.beat_timer.isActive() and beat_messages(self.cfg, self.current_source, False, False):
            self.beat_timer.start(0)

    def _stop_beats(self):
        self.beat_timer.stop()
        self._beat_pulse = self._beat_toggle = False
        self._last_rr = None

    def _beat_interval_ms(self):
        """Real beat timing if the monitor reports it, otherwise an estimate from BPM."""
        if self._last_rr and time.monotonic() - self._last_rr[1] <= RR_MAX_AGE_SECONDS:
            interval = self._last_rr[0]
        else:
            interval = round(60000 / self.last_hr_value)
        return min(max(interval, BEAT_MIN_INTERVAL_MS), BEAT_MAX_INTERVAL_MS)

    @Slot()
    def _beat(self):
        """Alternate between the start of a beat and the end of its short pulse."""
        if not self.last_hr_value:
            return
        self._beat_pulse = not self._beat_pulse
        if self._beat_pulse:
            self._beat_toggle = not self._beat_toggle
            delay = BEAT_PULSE_MS
        else:
            delay = self._beat_interval_ms() - BEAT_PULSE_MS
        self.beat_timer.start(delay)
        self._send_osc_messages(beat_messages(self.cfg, self.current_source, self._beat_pulse, self._beat_toggle))

    @Slot(object)
    def on_osc_relay(self, packet):
        if not self._is_current_worker_signal():
            return
        for timed in OscPacket(packet.dgram).messages:
            if timed.message.params:
                self.osc_seen_types[timed.message.address] = OSC_TYPE_LABELS.get(type(timed.message.params[0]), "Other")
        if not self.cfg.get("osc_input_relay", True):
            return
        try:
            packets = remap_relay_packet(packet, self.cfg, self._output_dirty)
        except Exception:
            logger.exception("Error preparing OSC relay packet")
            return
        connected_target = relay_routes(self.cfg).get(self.cfg.get("osc_input_connected_path"))
        if connected_target:
            for outgoing in packets:
                for timed in OscPacket(outgoing.dgram).messages:
                    if timed.message.address == connected_target:
                        self._last_relay_connected = bool(timed.message.params[0])
        for client in self.osc_clients:
            for outgoing in packets:
                try:
                    client.send(outgoing)
                except Exception as exc:
                    logger.error("Error relaying OSC: %s", exc)

    def _send_osc_input_connected(self, connected):
        path = relay_routes(self.cfg).get(self.cfg.get("osc_input_connected_path"))
        if path and self._last_relay_connected != bool(connected):
            self._send_osc_messages([(path, bool(connected))])
            self._last_relay_connected = bool(connected)

    @Slot(bool)
    def on_osc_input_connection(self, connected):
        if self._is_current_worker_signal():
            self._send_osc_input_connected(connected)

    @Slot(str)
    def on_osc_stream_lost(self, reason):
        if not self._is_current_worker_signal():
            return
        self._send_osc_input_connected(False)
        self._clear_live_heart_rate()
        self._last_status_text = reason
        self.status_label.setText(f"Status: {reason}")
        self._set_connect_button("Stop listening", True)
        self._refresh_tray_state()
        logger.info("%s", reason)

    # ---------------------------
    # Status updates
    # ---------------------------
    @Slot(str)
    def on_status_update(self, text: str):
        if not self._is_current_worker_signal():
            return
        self._handle_source_status(text)

    def _handle_source_status(self, text: str):
        self.status_label.setText(f"Status: {text}")
        logger.info(f"Status: {text}")
        self._last_status_text = text.splitlines()[0].strip() or "Idle"
        self._refresh_tray_state()

        lower = text.lower()

        if self.current_source == "osc_input":
            if lower.startswith(("listening for osc", "connected.")):
                self._set_connect_button("Stop listening", True)
            elif "error" in lower:
                if isinstance(self.worker, OscInputWorker):
                    self._send_osc_input_connected(False)
                self._clear_live_heart_rate()
                self._set_connect_button("Connect", True)
                # A listener bind failure is actionable; do not enter a BLE-style reconnect cycle.
                QMessageBox.warning(self, "OSC Input / Relay", text)
            return

        # Mirror the asynchronous BLE/WebSocket phase on the button itself.
        if lower.startswith("searching for"):
            self._set_connect_button("Searching…", False)
        elif lower.startswith("connecting to") or lower.startswith("connecting to pulsoid"):
            self._set_connect_button("Connecting…", False)
        elif lower.startswith("connected."):
            self._set_connect_button("Connected", False)

        if "connection error" in lower:
            if not self.reconnecting:
                self.reconnecting = True
                self._enter_reconnect_cycle()

            if self._reconnect_time_exceeded():
                self._exit_reconnect_cycle_to_idle("reconnect timeout")
                return

            self._clear_live_heart_rate()
            logger.warning("Connection error reported; initiating reconnect.")
            self.reconnect()
            return

        if ("error" in lower or "not found" in lower or "failed" in lower or "token not set" in lower) and not self.reconnecting:
            self._clear_live_heart_rate()
            QMessageBox.warning(self, "Source", text)
            self._set_connect_button("Connect", True)

    # ---------------------------
    # Watchdog reconnect
    # ---------------------------
    def check_heartbeat_timeout(self):
        # OSC is a passive listener; the receiver handles silence and resumes
        # automatically, with no reconnect timer or three-minute cutoff.
        if self.current_source == "osc_input":
            return
        # If we're already reconnecting/scheduled, just check timeout cutoff
        if self.reconnecting or self._reconnect_scheduled:
            if self.reconnecting and self._reconnect_time_exceeded():
                self._exit_reconnect_cycle_to_idle("reconnect timeout")
            return

        if not self.worker or not self.last_hr_time:
            return

        elapsed = time.time() - self.last_hr_time
        if elapsed > self.reconnect_timeout:
            self.reconnecting = True
            self._enter_reconnect_cycle()

            self._clear_live_heart_rate()

            msg = f"No HR received for {int(elapsed)}s → Reconnecting..."
            self.status_label.setText(f"Status: {msg}")
            self._set_connect_button("Reconnecting…", False)
            logger.warning(msg)

            if self._reconnect_time_exceeded():
                self._exit_reconnect_cycle_to_idle("reconnect timeout")
                return

            self.reconnect()

    def reconnect(self):
        if self._shutdown_started or self.current_source == "osc_input" or not self.reconnecting:
            return
        if self._reconnect_scheduled:
            return
        if self.reconnecting and self._reconnect_time_exceeded():
            self._exit_reconnect_cycle_to_idle("reconnect timeout")
            return

        # Cooldown to avoid thrashing DBus and triggering dbus_fast cleanup races
        if not self._can_attempt_reconnect_now():
            rem = self._remaining_reconnect_cooldown()
            self._reconnect_scheduled = True
            logger.info(f"Reconnect cooldown active; retrying in {rem:.1f}s...")
            self._schedule_reconnect(int(max(rem, 0.5) * 1000), self._restart_connection)
            return

        self.last_reconnect_attempt_at = time.time()

        self._reconnect_scheduled = True
        if not self.stop_worker():
            self._reconnect_scheduled = False
            logger.warning("Previous worker is still stopping; reconnect will be retried shortly.")
            self._schedule_reconnect(1000, self.reconnect)
            return

        logger.info(f"Attempting reconnect in {self.reconnect_delay_seconds} seconds...")
        self._schedule_reconnect(int(self.reconnect_delay_seconds * 1000), self._restart_connection)

    def _restart_connection(self):
        if self._shutdown_started or not self.reconnecting or self.current_source == "osc_input":
            return
        self._reconnect_scheduled = False

        if self.reconnecting and self._reconnect_time_exceeded():
            self._exit_reconnect_cycle_to_idle("reconnect timeout")
            return

        self.status_label.setText("Status: Reconnecting…")
        self._set_connect_button("Reconnecting…", False)
        self.start_worker()

    # ---------------------------
    # Heartbeat log
    # ---------------------------
    def log_heartbeat_status(self):
        if self.last_hr_time and self.last_hr_value is not None:
            last_hr_ts = datetime.fromtimestamp(self.last_hr_time).strftime("%H:%M:%S")
            rssi_part = ""
            if self.current_source == "polar" and self.discovery_rssi is not None:
                rssi_part = f", discovery RSSI: {self.discovery_rssi} dBm"
            logger.info(
                f"Still connected, last HR at {last_hr_ts} ({self.last_hr_value} bpm)"
                f"{rssi_part}, source={self.current_source}"
            )
        elif self.worker and self.current_source == "osc_input":
            logger.info("OSC listener is waiting for incoming heart rate.")
        elif self.worker:
            logger.warning(f"Worker is running, but no heart rate received yet. source={self.current_source}")

    def closeEvent(self, event):
        # Never block an actual quit or the desktop session ending.
        if (self.cfg.get("close_to_tray", True) and self._can_hide_to_tray()
                and not QApplication.instance().isSavingSession()):
            event.ignore()
            self.hide_to_tray()
            return
        self.shutdown()
        event.accept()
        QApplication.instance().quit()


def log_runtime_versions():
    logger.info("Python %s", sys.version.split()[0])
    for package in ("bleak", "dbus-fast", "PySide6", "pyqtgraph", "python-osc", "websockets", "pypresence"):
        try:
            logger.info("Dependency %s=%s", package, package_version(package))
        except PackageNotFoundError:
            logger.warning("Dependency %s version unavailable", package)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="LucyHR — heart rate to VRChat OSC")
    parser.add_argument("--version", action="version", version=f"LucyHR {APP_VERSION}")
    parser.add_argument(
        "--connect",
        action="store_true",
        help="Ensure the configured heart-rate connection is active.",
    )
    parser.add_argument(
        "--minimized", "--tray",
        dest="minimized",
        action="store_true",
        help="Ensure LucyHR is hidden in the system tray. --tray is an alias.",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Ensure the LucyHR window is visible.",
    )
    parser.add_argument(
        "--quit",
        action="store_true",
        help="Ask an already-running LucyHR instance to exit.",
    )
    return parser.parse_known_args(argv)


def command_sequence(argv):
    """Preserve CLI order so contradictory visibility flags use last-one-wins semantics."""
    commands = []
    for arg in argv:
        if arg == "--connect":
            commands.append("connect")
        elif arg in ("--minimized", "--tray"):
            commands.append("minimized")
        elif arg == "--show":
            commands.append("show")
        elif arg == "--quit":
            commands.append("quit")
    return commands


def instance_server_name():
    user = getpass.getuser() or "user"
    safe_user = "".join(c if c.isalnum() or c in "-_" else "_" for c in user)
    return f"lucyhr-{safe_user}"


def forward_to_existing_instance(commands) -> bool:
    # Blocking local IPC works with QCoreApplication; no display or GUI is needed.
    client = QLocalSocket()
    try:
        client.connectToServer(instance_server_name())
        if (client.state() != QLocalSocket.LocalSocketState.ConnectedState
                and not client.waitForConnected(250)):
            # Only an absent/stale endpoint means it is safe to try starting a GUI.
            if client.error() in (QLocalSocket.LocalSocketError.ServerNotFoundError,
                                  QLocalSocket.LocalSocketError.ConnectionRefusedError):
                return False
            raise RuntimeError(f"Could not contact LucyHR: {client.errorString()}")

        payload = json.dumps({"commands": commands or ["show"]}).encode("utf-8") + b"\n"
        if client.write(payload) != len(payload):
            raise RuntimeError(f"Could not write LucyHR commands: {client.errorString()}")
        client.flush()
        deadline = time.monotonic() + 1.0
        while client.bytesToWrite() > 0:
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0 or not client.waitForBytesWritten(remaining):
                if client.bytesToWrite() > 0:
                    raise RuntimeError(f"Could not send LucyHR commands: {client.errorString()}")
        client.disconnectFromServer()
        logger.info("Forwarded commands to existing LucyHR instance: %s", commands or ["show"])
        return True
    finally:
        client.close()


class InstanceCommandServer(QLocalServer):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.newConnection.connect(self._on_new_connection)

    def start(self):
        name = instance_server_name()
        if self.listen(name):
            logger.info("Single-instance command server listening as %s", name)
            return True
        QLocalServer.removeServer(name)
        if self.listen(name):
            logger.info("Removed stale single-instance socket and listening as %s", name)
            return True
        logger.error("Unable to start single-instance command server: %s", self.errorString())
        return False

    def _on_new_connection(self):
        while self.hasPendingConnections():
            client = self.nextPendingConnection()
            client.readyRead.connect(lambda s=client: self._read_commands(s))
            client.disconnected.connect(client.deleteLater)
            if client.bytesAvailable():
                self._read_commands(client)
            if client.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                client.deleteLater()

    def _read_commands(self, client):
        # QLocalSocket is a stream: a readyRead signal may contain only part of
        # a JSON message. The sender already uses newline-delimited frames.
        while client.canReadLine():
            raw = bytes(client.readLine()).decode("utf-8", errors="replace").strip()
            try:
                payload = json.loads(raw)
                commands = payload["commands"]
                if not isinstance(commands, list) or not all(
                    isinstance(c, str) and c in ("connect", "minimized", "show", "quit") for c in commands
                ):
                    raise ValueError("invalid command list")
            except (ValueError, KeyError, TypeError):
                logger.warning("Ignoring malformed single-instance command payload: %r", raw)
                continue
            logger.info("Received commands from secondary LucyHR invocation: %s", commands)
            self.window.apply_commands(commands)
            if "quit" in commands:
                return


def main():
    raw_argv = sys.argv[1:]
    args, qt_args = parse_args(raw_argv)
    commands = command_sequence(raw_argv)
    log_runtime_versions()

    # Secondary invocations are command clients, not graphical applications.
    # QCoreApplication supplies Qt's local-socket infrastructure without loading
    # a platform plugin. Destroy it before creating the real QApplication.
    core_app = QCoreApplication([sys.argv[0]])
    try:
        if forward_to_existing_instance(commands):
            return 0
    except RuntimeError as exc:
        logger.error("%s", exc)
        print(f"LucyHR: {exc}", file=sys.stderr)
        return 1
    finally:
        core_app.shutdown()

    # A quit request never needs to start a new GUI.
    if args.quit:
        logger.info("--quit requested but LucyHR is not running; nothing to do.")
        return 0

    # Starting the first instance still requires a desktop session on Linux.
    # Preserve explicitly selected non-desktop platforms (e.g. CI's offscreen).
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        explicit_platform_arg = any(arg == "-platform" or arg.startswith("-platform=") for arg in qt_args)
        platforms = os.environ.get("QT_QPA_PLATFORM", "").split(";")
        desktop_platforms = {"", "xcb", "wayland", "wayland-egl", "wayland-brcm"}
        if not explicit_platform_arg and all(p.split(":", 1)[0].strip().lower() in desktop_platforms for p in platforms):
            message = ("No running LucyHR instance and no graphical display available. "
                       "Launch LucyHR from your desktop session or import its display environment into the service.")
            logger.error(message)
            print(f"LucyHR: {message}", file=sys.stderr)
            return 1

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("LucyHR")
    app.setApplicationVersion(APP_VERSION)
    app.setWindowIcon(QIcon(str(resource_path("lucyhr.png"))))
    app.setDesktopFileName("lucyhr")
    app.setQuitOnLastWindowClosed(False)

    win = MainWindow()
    app.aboutToQuit.connect(win.shutdown)
    # Python signal handlers run on the GUI thread; keep it responsive to SIGINT/SIGTERM.
    signal_timer = QTimer(app)
    signal_timer.timeout.connect(lambda: None)
    signal_timer.start(200)
    def request_shutdown(_signum, _frame):
        QTimer.singleShot(0, win.quit_application)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_shutdown)

    server = InstanceCommandServer(win)
    server.start()
    win._instance_server = server

    # Normal startup shows the UI unless the requested final visibility state is minimized.
    visibility = "show"
    for command in commands:
        if command == "minimized":
            visibility = "minimized"
        elif command == "show":
            visibility = "show"

    if visibility == "minimized":
        win.hide_to_tray()
        logger.info("Started minimized to system tray.")
    else:
        win.show_window()

    # Apply state-changing commands after construction. Visibility was already applied above.
    startup_commands = [c for c in commands if c not in ("show", "minimized")]
    if startup_commands:
        QTimer.singleShot(250, lambda: win.apply_commands(startup_commands))

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
