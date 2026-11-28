import json
import os
from pathlib import Path
import subprocess
import tempfile


APP_ID = "local.monitorstereo.MonitorStereo"
APP_NAME = "Monitor-Stereo"
SINK = "monitor-stereo"
SERVICE = "monitor-stereo.service"
SIDES = ("left", "right")


def xdg(variable, fallback):
    value = os.environ.get(variable)
    return Path(value) if value else Path.home() / fallback


CONFIG_HOME = xdg("XDG_CONFIG_HOME", ".config")
DATA_HOME = xdg("XDG_DATA_HOME", ".local/share")
STATE_HOME = xdg("XDG_STATE_HOME", ".local/state")
CONFIG = CONFIG_HOME / "monitor-stereo"
STATE = STATE_HOME / "monitor-stereo"
ROUTE_STATE = STATE / "route.json"
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "monitor-stereo"


def run(*args, timeout=5):
    env = dict(os.environ, LC_ALL="C")
    return subprocess.run(
        args, check=True, capture_output=True, text=True, timeout=timeout, env=env
    ).stdout.strip()


def pactl_list(kind):
    return json.loads(run("pactl", "-f", "json", "list", kind))


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def atomic_write(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
            os.fchmod(handle.fileno(), mode)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def write_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
