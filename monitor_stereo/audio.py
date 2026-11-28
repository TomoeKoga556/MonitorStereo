import json
import math
import subprocess

from .common import APP_NAME, RUNTIME, SINK, atomic_write, pactl_list, run


RATE = 48000
CORRECTION = {"level": 0.0, "bass": 0.0, "mid": 0.0, "treble": 0.0, "delay": 0.0}
LIMITS = {"level": (-24, 0), "bass": (-6, 6), "mid": (-6, 6),
          "treble": (-6, 6), "delay": (0, 50)}
BANDS = {"bass": 250, "mid": 1000, "treble": 4000}
CHANNELS = ["FL", "FR"]
BRANCH_PREFIX = "monitor-stereo."


def correction(values):
    if not isinstance(values, dict):
        raise ValueError("Invalid speaker settings.")
    result = {}
    for name, (low, high) in LIMITS.items():
        value = float(values.get(name, CORRECTION[name]))
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"Invalid value for {name}.")
        result[name] = round(value, 2)
    return result


def node(name, label, *, control=None, config=None):
    data = {"type": "builtin", "name": name, "label": label}
    if control:
        data["control"] = control
    if config:
        data["config"] = config
    return data


def graph(side, values):
    if side not in (None, "left", "right"):
        raise ValueError("Unknown stereo channel.")
    nodes = [node("left", "copy"), node("right", "copy")]
    inputs = ["left:In", "right:In"]
    if side is None:
        return {"nodes": nodes, "inputs": inputs, "outputs": ["left:Out", "right:Out"]}

    values = correction(values)
    links = []
    current = f"{side}:Out"

    def append(name, label, control=None, config=None, input_port="In"):
        nonlocal current
        nodes.append(node(name, label, control=control, config=config))
        links.append({"output": current, "input": f"{name}:{input_port}"})
        current = f"{name}:Out"

    for name, freq in BANDS.items():
        if values[name]:
            append(name, "bq_peaking", {"Freq": freq, "Q": 0.8, "Gain": values[name]})
    if values["delay"]:
        append("delay", "delay", {"Delay (s)": values["delay"] / 1000},
               {"max-delay": 0.05})
    headroom = sum(max(0, values[name]) for name in BANDS)
    gain = 10 ** ((values["level"] - headroom) / 20)
    append("level", "mixer", {"Gain 1": gain}, input_port="In 1")
    outputs = []
    for name in ("out_l", "out_r"):
        nodes.append(node(name, "copy"))
        links.append({"output": current, "input": f"{name}:In"})
        outputs.append(f"{name}:Out")
    return {"nodes": nodes, "links": links, "inputs": inputs, "outputs": outputs}


def filter_config(name, source, target, side, values):
    props = {
        "audio.channels": 2,
        "audio.position": CHANNELS,
        "node.passive": True,
        "node.dont-fallback": True,
        "node.dont-reconnect": True,
        "node.dont-move": True,
        "stream.dont-remix": True,
    }
    return {
        "context.properties": {"log.level": 2},
        "context.spa-libs": {
            "audio.convert.*": "audioconvert/libspa-audioconvert",
            "support.*": "support/libspa-support",
        },
        "context.modules": [
            {"name": name} for name in (
                "libpipewire-module-protocol-native",
                "libpipewire-module-client-node",
                "libpipewire-module-adapter",
            )
        ] + [{
            "name": "libpipewire-module-filter-chain",
            "args": {
                "node.description": APP_NAME,
                "filter.graph": graph(side, values),
                "capture.props": {
                    **props, "node.name": f"{name}.in", "target.object": source,
                    "stream.capture.sink": True,
                },
                "playback.props": {
                    **props, "node.name": f"{name}.out", "target.object": target,
                },
            },
        }],
    }


def stop(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def open_sink(name=SINK):
    properties = {
        "factory.name": "support.null-audio-sink",
        "node.name": name,
        "node.description": APP_NAME,
        "media.class": "Audio/Sink",
        "audio.position": CHANNELS,
        "object.linger": False,
        "node.virtual": True,
        "monitor.channel-volumes": True,
        "priority.session": 1,
    }
    return subprocess.Popen(
        ["pw-cli", "-m", "create-node", "adapter", json.dumps(properties)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    )


class Branch:
    def __init__(self, name, source, target, side, values, directory=RUNTIME):
        self.name = name
        self.target = target
        self.signature = (target, side, values)
        self.path = directory / f"{name}.conf"
        atomic_write(self.path, spa_json(filter_config(name, source, target, side, values)))
        try:
            self.process = subprocess.Popen(
                ["pipewire", "-c", str(self.path)], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
        except OSError:
            self.path.unlink(missing_ok=True)
            raise

    def close(self):
        stop(self.process)
        self.path.unlink(missing_ok=True)


def spa_json(value):
    if isinstance(value, dict):
        return "{ " + " ".join(f"{json.dumps(key)} = {spa_json(item)}"
                               for key, item in value.items()) + " }"
    if isinstance(value, list):
        return "[ " + " ".join(map(spa_json, value)) + " ]"
    return json.dumps(value)


def links_ready(source, branches):
    objects = json.loads(run("pw-dump", timeout=3))
    names = {
        obj["id"]: obj.get("info", {}).get("props", {}).get("node.name")
        for obj in objects if obj["type"] == "PipeWire:Interface:Node"
    }
    pairs = {}
    for obj in objects:
        if obj["type"] == "PipeWire:Interface:Link":
            info = obj["info"]
            if info.get("state") == "error":
                continue
            pair = names.get(info.get("output-node-id")), names.get(info.get("input-node-id"))
            pairs[pair] = pairs.get(pair, 0) + 1
    return {
        branch.name for branch in branches
        if pairs.get((source, f"{branch.name}.in"), 0) == 2
        and pairs.get((f"{branch.name}.out", branch.target), 0) == 2
    }


def move_streams(origins, destination, *, only=None):
    moved = set()
    if not origins:
        return moved
    sources = {sink["index"] for sink in pactl_list("sinks") if sink["name"] in origins}
    for stream in pactl_list("sink-inputs"):
        props = stream["properties"]
        serial = props.get("object.serial")
        if (stream["sink"] not in sources or props.get("node.name", "").startswith(BRANCH_PREFIX)
                or (only is not None and serial not in only)):
            continue
        try:
            run("pactl", "move-sink-input", str(stream["index"]), destination)
            if serial is not None:
                moved.add(serial)
        except subprocess.CalledProcessError:
            continue
    return moved
