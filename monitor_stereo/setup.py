from dataclasses import asdict
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

from .common import (
    APP_ID, APP_NAME, CONFIG, CONFIG_HOME, DATA_HOME, ROUTE_STATE, SERVICE, SIDES,
    STATE, atomic_write, pactl_list, read_json, run, write_json,
)
from .audio import spa_json
from .devices import discover
from .presence import compositor


ROOT = Path(__file__).resolve().parent.parent
LEGACY_NAME = "monitor-stereo.conf"
PROFILE_DIR = CONFIG_HOME / "alsa-card-profile/mixer/profile-sets"
RULE_DIR = CONFIG_HOME / "wireplumber/wireplumber.conf.d"
SETUP_STATE = STATE / "setup.json"
SERVICE_PATH = CONFIG_HOME / "systemd/user" / SERVICE
DESKTOP_PATH = DATA_HOME / "applications" / f"{APP_ID}.desktop"
PROFILE_SOURCES = (
    Path("/usr/share/alsa-card-profile/mixer/profile-sets/default.conf"),
    Path("/usr/share/alsa-card-profile/profile-sets/default.conf"),
)


def wait_for(check, timeout=8):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            if check():
                return
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(0.2)
    raise RuntimeError("Timed out waiting for the audio devices.")


def restart_wireplumber():
    run("systemctl", "--user", "restart", "wireplumber.service", timeout=12)


def card_state():
    return {card["name"]: card for card in pactl_list("cards")}


def sink_state():
    return {sink["name"]: sink for sink in pactl_list("sinks")}


def device_paths(card):
    name = "monitor-stereo-" + sha256(card.encode()).hexdigest()[:12] + ".conf"
    return PROFILE_DIR / name, RULE_DIR / ("81-" + name)


def legacy_card(cards):
    matches = [card for card in cards.values()
               if card.get("properties", {}).get("device.profile-set") == LEGACY_NAME]
    return matches[0] if len(matches) == 1 else None


def migrate_pair():
    path = CONFIG / "settings.json"
    settings = read_json(path, {})
    if not settings or "outputs" in settings:
        return
    cards = card_state()
    card = legacy_card(cards)
    if not card:
        return
    sinks = sink_state()
    outputs = [item for item in discover(list(cards.values()), list(sinks.values()))
               if item.card == card["name"] and item.sink in sinks]
    if len(outputs) != 2:
        return
    displays = compositor()
    outputs.sort(key=lambda item: (displays.get(item.connector.split("-", 1)[-1], {}).get("x", 0), item.port))
    settings["outputs"] = {side: asdict(item) for side, item in zip(SIDES, outputs)}
    write_json(path, settings)
    measurement_path = STATE / "measurement.json"
    measurement = read_json(measurement_path, {})
    if measurement and "outputs" not in measurement:
        measurement["outputs"] = {side: item["id"] for side, item in settings["outputs"].items()}
        write_json(measurement_path, measurement)
    snapshot = read_json(SETUP_STATE, {})
    snapshot["legacy"] = {card["name"]: {"profile": card["active_profile"]}}
    write_json(SETUP_STATE, snapshot)


def profile_spec(stock, current, outputs):
    mappings = set(re.findall(r"^\[Mapping ([^\]]+)\]", stock, re.MULTILINE))
    selected = {item.mapping for item in outputs}
    if not selected or not selected <= mappings:
        raise RuntimeError("The selected audio ports have no compatible stereo profile.")
    parts = [part.split(":", 1) for part in current.split("+") if ":" in part]
    if current != "off" and (not parts or any(value not in mappings for _, value in parts)):
        raise RuntimeError("The active card profile is not compatible with automatic setup. "
                           "Expose both stereo outputs in your sound settings first.")
    output = sorted(selected | {name for direction, name in parts if direction == "output"})
    input_ = sorted({name for direction, name in parts if direction == "input"})
    identifier = "monitor-stereo-" + sha256(" ".join(output + ["|"] + input_).encode()).hexdigest()[:12]
    config = f"\n[Profile {identifier}]\ndescription = Monitor Stereo\n"
    config += "output-mappings = " + " ".join(output) + "\npriority = 5700\n"
    if input_:
        config += "input-mappings = " + " ".join(input_) + "\n"
    return identifier, stock + "\n" + config


def set_profile(card, profile):
    run("pactl", "set-card-profile", card, profile)


def prepare_outputs(outputs):
    sinks = sink_state()
    if len({item.sink for item in outputs.values()}) != len(SIDES):
        raise RuntimeError("Choose two different stereo outputs.")
    if all(item.sink in sinks for item in outputs.values()):
        return outputs
    groups = {}
    for item in outputs.values():
        if item.card:
            groups.setdefault(item.card, []).append(item)
        elif item.sink not in sinks:
            raise RuntimeError(f"The output disappeared: {item.name}. Refresh the device list.")
    cards = card_state()
    snapshot = read_json(SETUP_STATE, {})
    managed = dict(snapshot.get("profiles", {}))
    changes, backups, original = {}, {}, {}
    stock = next((path for path in PROFILE_SOURCES if path.is_file()), None)
    default = run("pactl", "get-default-sink")
    for card, requested in groups.items():
        if all(item.sink in sinks for item in requested):
            continue
        if card not in cards or stock is None:
            raise RuntimeError("The audio card or its ALSA profile files could not be found.")
        current = cards[card]["active_profile"]
        properties = cards[card].get("properties", {})
        prior = managed.get(card)
        active_set = properties.get("device.profile-set") or "default.conf"
        profile_path, rule_path = device_paths(card)
        if active_set not in {"default.conf", LEGACY_NAME, profile_path.name}:
            raise RuntimeError("This card already uses a custom ALSA profile. "
                               "Expose the stereo outputs in that profile first.")
        original[card] = current
        base_profile = prior["original"] if prior else current
        identifier, contents = profile_spec(stock.read_text(), base_profile, requested)
        rule = {"monitor.alsa.rules": [{
            "matches": [{"device.name": card}],
            "actions": {"update-props": {"device.profile-set": profile_path.name}},
        }]}
        for path, content in ((profile_path, contents), (rule_path, spa_json(rule))):
            if path.exists() and not prior:
                raise RuntimeError(f"An existing configuration occupies {path}.")
            backups[path] = path.read_text() if path.exists() else None
            changes[path] = content
        managed[card] = {"original": prior["original"] if prior else current, "profile": identifier}
    def resolve_outputs():
        nonlocal outputs
        current_sinks = sink_state()
        choices = {item.id: item for item in discover(sinks=list(current_sinks.values()))}
        resolved = {side: choices.get(item.id, item) for side, item in outputs.items()}
        if not {item.sink for item in resolved.values()} <= current_sinks.keys():
            return False
        outputs = resolved
        return True

    try:
        for path, content in changes.items():
            atomic_write(path, content, mode=0o644)
        restart_wireplumber()
        for card in original:
            profile = managed[card]["profile"]
            wait_for(lambda: profile in card_state().get(card, {}).get("profiles", {}))
        for attempt in range(2):
            for card in original:
                set_profile(card, managed[card]["profile"])
            try:
                wait_for(resolve_outputs)
                break
            except RuntimeError:
                if attempt:
                    raise
        write_json(SETUP_STATE, {**snapshot, "profiles": managed})
    except Exception:
        for path, backup in backups.items():
            if backup is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, backup, mode=0o644)
        restart_wireplumber()
        for card, profile in original.items():
            try:
                wait_for(lambda: profile in card_state().get(card, {}).get("profiles", {}))
                set_profile(card, profile)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                continue
        if default in sink_state():
            run("pactl", "set-default-sink", default)
        raise
    return outputs


def install():
    for command in ("pactl", "pipewire", "pw-cli", "pw-dump", "paplay", "parec", "systemctl"):
        if shutil.which(command) is None:
            raise RuntimeError(f"Missing command: {command}")
    import_module("numpy")
    gi = import_module("gi")
    gi.require_version("Adw", "1")
    import_module("gi.repository.Adw")
    migrate_pair()
    launcher = ROOT / "monitor-stereo"
    executable = json.dumps(str(launcher).replace("%", "%%"))
    for path in (SERVICE_PATH, DESKTOP_PATH):
        if path.exists() and str(launcher) not in path.read_text():
            raise RuntimeError(f"An existing installation occupies {path}.")
    atomic_write(SERVICE_PATH, f"""[Unit]
Description={APP_NAME}
PartOf=graphical-session.target
After=pipewire.service pipewire-pulse.service wireplumber.service
Wants=pipewire-pulse.service wireplumber.service

[Service]
ExecStart={executable} service
Restart=on-failure
RestartSec=2
KillMode=mixed
TimeoutStopSec=10
UMask=0077

[Install]
WantedBy=default.target graphical-session.target
""", mode=0o644)
    atomic_write(DESKTOP_PATH, f"""[Desktop Entry]
Type=Application
Name={APP_NAME}
Comment=Stereo routing and speaker calibration for two monitors
Exec={executable}
Icon=multimedia-volume-control
Terminal=false
Categories=AudioVideo;Audio;
StartupNotify=true
""", mode=0o644)
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", SERVICE)
    run("systemctl", "--user", "restart", SERVICE, timeout=15)
    print(f"{APP_NAME} installed and enabled.")


def uninstall():
    launcher = ROOT / "monitor-stereo"
    for path in (SERVICE_PATH, DESKTOP_PATH):
        if path.exists() and str(launcher) not in path.read_text():
            raise RuntimeError(f"The file belongs to another installation: {path}.")
    if SERVICE_PATH.exists():
        run("systemctl", "--user", "disable", "--now", SERVICE, timeout=15)
    for path in (SERVICE_PATH, DESKTOP_PATH):
        path.unlink(missing_ok=True)
    run("systemctl", "--user", "daemon-reload")
    snapshot = read_json(SETUP_STATE, {})
    original = {}
    for card, info in snapshot.get("profiles", {}).items():
        for path in device_paths(card):
            path.unlink(missing_ok=True)
        original[card] = info["original"]
    if snapshot.get("profile"):
        card = next(iter(snapshot.get("legacy", {})), None)
        if not card:
            device = legacy_card(card_state())
            card = device["name"] if device else None
        if card:
            original[card] = snapshot["profile"]
            (PROFILE_DIR / LEGACY_NAME).unlink(missing_ok=True)
            (RULE_DIR / "80-monitor-stereo.conf").unlink(missing_ok=True)
        volume = snapshot.get("dp_volume")
        if volume:
            sink = sink_state().get(volume["name"])
            values = [channel["value"] for channel in sink["volume"].values()] if sink else []
            if values == volume["applied"]:
                run("pactl", "set-sink-volume", volume["name"], *map(str, volume["before"]))
    if original:
        restart_wireplumber()
        for card, profile in original.items():
            if card in card_state():
                wait_for(lambda: profile in card_state().get(card, {}).get("profiles", {}))
                set_profile(card, profile)
    SETUP_STATE.unlink(missing_ok=True)
    ROUTE_STATE.unlink(missing_ok=True)
    print(f"{APP_NAME} uninstalled. Your speaker settings are saved.")
