import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from .common import run
from .devices import DRM


def connected(monitor, displays, ports, sinks):
    connector = monitor.connector.split("-", 1)[1] if monitor.connector else ""
    screen = displays.get(connector)
    if screen and (screen.get("disabled") or screen.get("dpmsStatus") is False):
        return False
    if connector:
        path = DRM / monitor.connector / "status"
        try:
            if path.read_text().strip() == "disconnected":
                return False
        except OSError:
            pass
    return monitor.sink in sinks and ports.get(monitor.port) not in ("not available", "unavailable")


def compositor():
    if not shutil.which("hyprctl"):
        return {}
    try:
        rows = json.loads(run("hyprctl", "-j", "monitors", "all", timeout=1))
    except (OSError, ValueError, subprocess.SubprocessError):
        try:
            instances = json.loads(run("hyprctl", "-j", "instances", timeout=1))
            if len(instances) != 1:
                return {}
            rows = json.loads(run("hyprctl", "-i", instances[0]["instance"],
                                  "-j", "monitors", "all", timeout=1))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return {}
    return {row["name"]: row for row in rows}


def bus_identity(bus):
    return (Path(f"/sys/bus/i2c/devices/i2c-{bus}") / "name").read_text().strip()


def scan_ddc(outputs):
    if not shutil.which("ddcutil"):
        return {}
    matches = {side: [] for side in outputs}
    for display in re.split(r"\n\s*\n(?=Display|Invalid|Phantom)", run("ddcutil", "detect", timeout=12)):
        bus = re.search(r"I2C bus:\s*/dev/i2c-(\d+)", display)
        model = re.search(r"^\s*Model:\s*([^\n]+)", display, re.MULTILINE)
        if bus and model:
            connector = re.search(r"DRM connector:\s*(\S+)", display)
            for side, item in outputs.items():
                if model[1].strip() == item.model and (not connector or
                        not item.connector or connector[1] == item.connector):
                    matches[side].append(bus_identity(int(bus[1])))
    result = {side: buses[0] for side, buses in matches.items() if len(buses) == 1}
    return {side: bus for side, bus in result.items() if list(result.values()).count(bus) == 1}


def current_bus(identity):
    for path in Path("/sys/bus/i2c/devices").glob("i2c-*"):
        try:
            if (path / "name").read_text().strip() == identity:
                return int(path.name.removeprefix("i2c-"))
        except (OSError, ValueError):
            continue
    return None


def read_power(identity):
    bus = current_bus(identity)
    if bus is None or not os.access(f"/dev/i2c-{bus}", os.R_OK | os.W_OK):
        return "unknown"
    try:
        output = run("ddcutil", "getvcp", "D6", "--bus", str(bus), "--terse", timeout=3)
    except subprocess.CalledProcessError as error:
        message = (error.stdout + error.stderr).casefold()
        if any(fragment in message for fragment in (
            "asleep", "no monitor detected", "no display", "no response",
            "null response", "disconnected display", "display disconnected",
        )):
            return "silent"
        return "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    value = re.search(r"VCP\s+D6\s+SNC\s+x([\da-f]{2})\b", output, re.IGNORECASE)
    if value and value[1] == "01":
        return "on"
    if value and value[1] in {"02", "03", "04", "05"}:
        return "off"
    return "unknown"


class Power:
    def __init__(self):
        self.previous = None
        self.count = 0
        self.is_off = False

    def update(self, value, off_signal):
        self.count = self.count + 1 if value == self.previous else 1
        self.previous = value
        if value == "on":
            self.is_off = False
        elif value == off_signal and self.count >= 2:
            self.is_off = True
        elif value == "unknown" and self.count >= 3:
            self.is_off = False


def select_outputs(available, mode):
    if mode == "auto":
        return set(available)
    return {mode} & set(available)
