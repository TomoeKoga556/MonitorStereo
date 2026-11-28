from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
import logging
import os
import signal
import socket
import subprocess
import time
import uuid

from .audio import BRANCH_PREFIX, CORRECTION, Branch, correction, links_ready, move_streams, open_sink, stop
from .common import (
    CONFIG, ROUTE_STATE, RUNTIME, SIDES, SINK, STATE, pactl_list,
    read_json, run, write_json,
)
from .devices import discover, selected_outputs
from .presence import Power, compositor, connected, read_power, select_outputs
from .setup import prepare_outputs, set_profile


SETTINGS = CONFIG / "settings.json"
ADDRESS = RUNTIME / "control.sock"
MAX_MESSAGE = 32768
KEYS = set(SIDES)
LOG = logging.getLogger(__name__)


def request(action, **args):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(90 if action == "outputs" else 6)
        sock.connect(str(ADDRESS))
        sock.sendall(json.dumps({"action": action, **args}).encode() + b"\n")
        with sock.makefile("rb") as stream:
            response = json.loads(stream.readline(MAX_MESSAGE))
    if "error" in response:
        raise RuntimeError(response["error"])
    return response["result"]


def load_settings():
    saved = read_json(SETTINGS, {})
    if not isinstance(saved, dict):
        raise ValueError("Invalid settings file.")
    return {
        "enabled": bool(saved.get("enabled", True)),
        "mode": saved.get("mode") if saved.get("mode") in KEYS | {"auto"} else "auto",
        "corrections": {key: correction(saved.get("corrections", {}).get(key, {})) for key in KEYS},
        "ddc": saved.get("ddc", {}),
        "outputs": saved.get("outputs", {}),
    }


class Router:
    def __init__(self):
        self.settings = load_settings()
        setup = read_json(STATE / "setup.json", {})
        self.previous = setup.get("default")
        self.profiles = {**setup.get("legacy", {}), **setup.get("profiles", {})}
        self.next_profile_check = 0
        self.saved_route = read_json(ROUTE_STATE, {})
        self.default_claim = None
        self.last_set = None
        self.redirected = None
        self.sink = None
        self.branches = {}
        self.ready_links = set()
        self.next_link_check = 0
        self.generation = 0
        self.deadline = 0
        self.next_retry = 0
        self.calibration = None
        self.state = {"mode": "idle", "monitors": {}, "ready": False, "default": None}
        self.power = {}
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.futures = {}
        self.next_probe = 0

    @property
    def monitor_sinks(self):
        return {item.sink for item in selected_outputs(self.settings).values()}

    def handle(self, data):
        action = data["action"]
        if action == "status":
            return {**self.state, "settings": self.settings, "calibrating": bool(self.calibration)}
        if action in ("enable", "mode", "corrections", "ddc", "outputs") and self.calibration:
            raise RuntimeError("Calibration is already in progress.")
        updated = dict(self.settings)
        if action == "enable":
            updated["enabled"] = bool(data["enabled"])
            if updated["enabled"]:
                self.default_claim = True
                self.last_set = None
        elif action == "outputs":
            discovered = {item.id: item for item in discover()}
            try:
                outputs = {key: discovered[data[key]] for key in SIDES}
            except KeyError:
                raise ValueError("Select two available stereo outputs.") from None
            outputs = prepare_outputs(outputs)
            setup = read_json(STATE / "setup.json", {})
            self.profiles = {**setup.get("legacy", {}), **setup.get("profiles", {})}
            previous = {item.id: key for key, item in selected_outputs(self.settings).items()}
            updated["outputs"] = {key: asdict(item) for key, item in outputs.items()}
            updated["corrections"] = {
                key: self.settings["corrections"].get(previous.get(item.id), CORRECTION)
                for key, item in outputs.items()
            }
            updated["ddc"] = {key: profile for key, item in outputs.items()
                              if (profile := self.settings["ddc"].get(previous.get(item.id)))}
            self.power.clear()
            for future in self.futures.values():
                future.cancel()
            self.futures.clear()
            updated.update(enabled=True, mode="auto")
            self.default_claim = True
            self.last_set = None
        elif action == "mode" and data["mode"] in KEYS | {"auto"}:
            updated["mode"] = data["mode"]
        elif action == "corrections":
            updated["corrections"] = {key: correction(data["values"][key]) for key in KEYS}
        elif action == "ddc":
            key, identity, off_signal = data["side"], data["identity"], data["off_signal"]
            if key not in KEYS or off_signal not in ("off", "silent") or not isinstance(identity, str):
                raise ValueError("Invalid DDC/CI setting.")
            updated["ddc"] = {**updated["ddc"], key: {"identity": identity, "off_signal": off_signal}}
            self.power.pop(key, None)
        elif action == "measure":
            if self.calibration:
                raise RuntimeError("Calibration is already in progress.")
            if self.state["mode"] != "split" or not self.state["ready"]:
                raise RuntimeError("Both outputs must be active to calibrate.")
            token = uuid.uuid4().hex
            self.calibration = (token, time.monotonic() + 35)
            self.state["ready"] = False
            return token
        elif action == "finish":
            if self.calibration and self.calibration[0] == data["token"]:
                self.calibration = None
            return True
        else:
            raise ValueError("Unknown command.")
        write_json(SETTINGS, updated)
        self.settings = updated
        return True

    def probe_power(self, now):
        configured = self.settings["ddc"]
        for key, future in list(self.futures.items()):
            if future.done():
                try:
                    if key in configured:
                        self.power.setdefault(key, Power()).update(
                            future.result(), configured[key]["off_signal"]
                        )
                except Exception as error:
                    LOG.warning("DDC/CI query failed: %s", error)
                del self.futures[key]
        if now < self.next_probe:
            return
        self.next_probe = now + 1.0
        for key, profile in configured.items():
            if key not in self.futures:
                self.futures[key] = self.pool.submit(read_power, profile["identity"])

    def tick(self):
        now = time.monotonic()
        self.probe_power(now)
        if self.calibration and now > self.calibration[1]:
            self.calibration = None
        outputs = selected_outputs(self.settings)
        cards = {item["name"]: item for item in pactl_list("cards")} if outputs else {}
        sinks = {item["name"]: item for item in pactl_list("sinks")}
        if self.settings["enabled"] and now >= self.next_profile_check:
            self.next_profile_check = now + 8
            for item in outputs.values():
                card, saved = cards.get(item.card), self.profiles.get(item.card)
                if card and saved and item.sink not in sinks:
                    profile = saved["profile"]
                    if profile in card["profiles"] and profile != card["active_profile"]:
                        set_profile(item.card, profile)
                        break
        current = run("pactl", "get-default-sink") if sinks else None
        displays = compositor()
        monitors = {}
        for key, monitor in outputs.items():
            ports = {name: port["availability"] for name, port in
                     cards.get(monitor.card, {}).get("ports", {}).items()}
            power = self.power.get(key)
            available = connected(monitor, displays, ports, sinks) and not (power and power.is_off)
            monitors[key] = {
                "available": bool(available), "ddc": key in self.settings["ddc"],
                "ddc_value": power.previous if power else None,
                "sink": monitor.sink in sinks,
            }
        available = {key for key, item in monitors.items() if item["available"]}
        selected = select_outputs(available, self.settings["mode"]) if self.settings["enabled"] else set()
        split = len(selected) == 2
        self.track_default(current, sinks)
        self.state = {
            "mode": "split" if split else next(iter(selected), "idle"),
            "monitors": monitors, "ready": False, "default": current,
        }
        if not selected:
            usable = available if not self.settings["enabled"] else set()
            self.release(sinks, current, usable)
            return

        if self.sink is None or self.sink.poll() is not None:
            self.close_graph()
            if now < self.next_retry:
                return
            self.sink = open_sink()
            self.deadline = now + 4
            return
        if SINK not in sinks:
            if now > self.deadline:
                self.close_graph()
                self.next_retry = now + 2
            return
        if now < self.next_retry:
            return

        values = self.settings["corrections"] if self.calibration is None else dict.fromkeys(KEYS, CORRECTION)
        changed = self.update_branches(selected, split, values)
        if changed:
            self.deadline = now + 4
        if changed or now >= self.next_link_check:
            self.ready_links = links_ready(SINK, self.branches.values())
            self.next_link_check = now + 5 if len(self.ready_links) == len(selected) else now
        if len(self.ready_links) != len(selected):
            if now > self.deadline:
                LOG.warning("Audio graph incomplete; switching to the system output.")
                self.release(sinks, current, available)
                self.next_retry = now + 2
            return
        self.deadline = now + 4
        self.state["ready"] = True
        if self.default_claim and current != SINK:
            if current in self.monitor_sinks or self.last_set is None:
                self.previous = current or self.previous
            run("pactl", "set-default-sink", SINK)
            self.last_set = SINK
            self.save_route(SINK)
            self.state["default"] = SINK
            move_streams({current} & self.monitor_sinks, SINK)
            if self.redirected:
                fallback, streams = self.redirected
                move_streams({fallback}, SINK, only=streams)
                self.redirected = None
        elif current == SINK:
            self.default_claim = True
            self.last_set = SINK
            self.save_route(SINK)

    def save_route(self, expected):
        if expected is None:
            if self.saved_route:
                ROUTE_STATE.unlink(missing_ok=True)
                self.saved_route = {}
            return
        updated = {"expected": expected, "previous": self.previous}
        if self.saved_route != updated:
            write_json(ROUTE_STATE, updated)
            self.saved_route = updated

    def track_default(self, current, sinks):
        if self.default_claim is None:
            expected = self.saved_route.get("expected")
            previous = self.saved_route.get("previous")
            resumable = bool(expected)
            self.default_claim = resumable or current in self.monitor_sinks | {SINK, None}
            if resumable:
                self.previous = previous
                if current == expected:
                    self.last_set = current
            elif not self.default_claim:
                self.save_route(None)
        if self.last_set == SINK and SINK not in sinks:
            self.last_set = None
        elif self.last_set is not None and current not in (None, self.last_set):
            self.default_claim = False
            self.last_set = None
            self.redirected = None
            self.save_route(None)

    def update_branches(self, selected, split, values):
        changed = False
        for key in set(self.branches) - selected:
            self.branches.pop(key).close()
            changed = True
        for key, monitor in selected_outputs(self.settings).items():
            if key not in selected:
                continue
            side = key if split else None
            settings = values[key] if split else CORRECTION
            old = self.branches.get(key)
            if old and old.signature == (monitor.sink, side, settings) and old.process.poll() is None:
                continue
            if old:
                self.branches.pop(key).close()
            self.generation += 1
            name = f"{BRANCH_PREFIX}{key}-{os.getpid()}-{self.generation}"
            self.branches[key] = Branch(name, SINK, monitor.sink, side, settings)
            changed = True
        return changed

    def release(self, sinks, current, usable):
        if current == SINK:
            monitor_sinks = [item.sink for key, item in selected_outputs(self.settings).items() if key in usable]
            candidates = [name for name in sinks if name != SINK and
                          (name in monitor_sinks or name not in self.monitor_sinks)
                          and not sinks[name]["properties"].get("node.virtual") == "true"]
            names = [self.previous, *monitor_sinks, *candidates]
            fallback = next((item for item in names if item in candidates), None)
            if fallback:
                run("pactl", "set-default-sink", fallback)
                self.last_set = fallback
                self.state["default"] = fallback
                self.save_route(fallback if self.settings["enabled"] else None)
                self.redirected = (fallback, move_streams({SINK}, fallback))
            else:
                self.last_set = None
                self.save_route(SINK if self.settings["enabled"] else None)
        self.close_graph()

    def close_graph(self):
        for branch in self.branches.values():
            branch.close()
        self.branches.clear()
        self.ready_links.clear()
        self.next_link_check = 0
        stop(self.sink)
        self.sink = None

    def close(self):
        try:
            sinks = {item["name"]: item for item in pactl_list("sinks")}
            usable = {key for key, monitor in self.state["monitors"].items() if monitor["available"]}
            current = run("pactl", "get-default-sink")
            self.track_default(current, sinks)
            self.release(sinks, current, usable)
        except (OSError, subprocess.SubprocessError):
            self.close_graph()
        finally:
            self.pool.shutdown(wait=False, cancel_futures=True)


def service():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    router = Router()
    running = True

    def stop_service(_signum, _frame):
        nonlocal running
        running = False

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop_service)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            try:
                request("status")
            except (OSError, ValueError):
                ADDRESS.unlink(missing_ok=True)
            else:
                raise RuntimeError("Monitor Stereo is already running.")
            server.bind(str(ADDRESS))
            ADDRESS.chmod(0o600)
            server.listen()
            next_tick = 0
            old_error = None
            while running:
                now = time.monotonic()
                if now >= next_tick:
                    try:
                        router.tick()
                        old_error = None
                    except (OSError, subprocess.SubprocessError, ValueError) as error:
                        message = str(error)
                        if message != old_error:
                            LOG.warning("Retrying the audio connection: %s", message)
                        old_error = message
                        router.state.update(ready=False, error=message)
                    next_tick = time.monotonic() + 0.85
                server.settimeout(max(0.02, next_tick - time.monotonic()))
                try:
                    client, _ = server.accept()
                except TimeoutError:
                    continue
                with client:
                    client.settimeout(0.4)
                    try:
                        data = json.loads(client.makefile("rb").readline(MAX_MESSAGE))
                        response = {"result": router.handle(data)}
                    except (ValueError, TypeError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                        response = {"error": str(error)}
                    try:
                        client.sendall(json.dumps(response).encode() + b"\n")
                    except OSError:
                        pass
    finally:
        router.close()
        if running is False:
            ADDRESS.unlink(missing_ok=True)
