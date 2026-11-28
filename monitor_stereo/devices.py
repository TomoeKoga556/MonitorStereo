from dataclasses import asdict, dataclass
from pathlib import Path
import re

from .common import SIDES, SINK, pactl_list


DRM = Path("/sys/class/drm")
STEREO = "front-left,front-right"


@dataclass(frozen=True)
class Output:
    id: str
    name: str
    sink: str
    card: str = ""
    port: str = ""
    connector: str = ""
    model: str = ""
    mapping: str = ""

    @property
    def label(self):
        detail = self.connector.split("-", 1)[1] if self.connector else self.port
        return f"{self.name} · {detail}" if detail else self.name


def read_edid_name(path):
    try:
        data = (path / "edid").read_bytes()
    except OSError:
        return ""
    for start in range(54, min(126, len(data) - 17), 18):
        if data[start:start + 5] == b"\0\0\0\xfc\0":
            return data[start + 5:start + 18].decode("ascii", errors="ignore").strip()
    return ""


def find_connector(model, card):
    if not model:
        return ""
    paths = [path for path in DRM.glob("card*-*") if read_edid_name(path) == model]
    match = re.fullmatch(r"alsa_card\.pci-(.+)\.\d+", card)
    if match:
        same_device = [path for path in paths if any(
            ancestor.name.rsplit(".", 1)[0] == match[1] for ancestor in path.resolve().parents
        )]
        if same_device:
            paths = same_device
    return paths[0].name if len(paths) == 1 else ""


def sink_for_port(sink, card, port):
    prefix = card["name"].replace("alsa_card.", "alsa_output.", 1)
    object_id = card.get("properties", {}).get("object.id")
    properties = sink.get("properties", {})
    active_port = sink.get("active_port")
    if isinstance(active_port, dict):
        active_port = active_port.get("name")
    return active_port == port and (
        sink["name"].startswith(prefix + ".") or
        (object_id is not None and properties.get("device.id") == object_id)
    )


def is_stereo_sink(sink):
    props = sink.get("properties", {})
    return (sink["name"] != SINK and sink.get("channel_map") == STEREO
            and str(props.get("node.virtual", "")).lower() != "true")


def discover(cards=None, sinks=None):
    cards = pactl_list("cards") if cards is None else cards
    sinks = pactl_list("sinks") if sinks is None else sinks
    stereo = [sink for sink in sinks if is_stereo_sink(sink)]
    result, assigned = [], set()
    for card in cards:
        for port, spec in card.get("ports", {}).items():
            if not re.fullmatch(r"hdmi-output-\d+", port):
                continue
            active = next((sink for sink in stereo if sink_for_port(sink, card, port)), None)
            mappings = [profile.removeprefix("output:") for profile in spec.get("profiles", [])
                        if re.fullmatch(r"output:hdmi-stereo(?:-extra\d+)?", profile)]
            mapping = next(iter(mappings), "")
            model = spec.get("properties", {}).get("device.product.name", "")
            availability = spec.get("availability")
            if not active and (not mapping or availability in {"not available", "unavailable"}
                               or (availability != "available" and not model)):
                continue
            name = card["name"]
            sink_name = (active or {}).get("name") or name.replace("alsa_card.", "alsa_output.", 1) + "." + mapping
            result.append(Output(
                f"{name}/{port}", model or (active or {}).get("description") or f"{name} ({port})",
                sink_name, name, port, find_connector(model, name), model, mapping,
            ))
            assigned.add(sink_name)
    for sink in stereo:
        name = sink["name"]
        if name not in assigned:
            result.append(Output(name, sink.get("description") or name, name))
    labels = [item.label for item in result]
    return sorted(result, key=lambda item: (labels.count(item.label) > 1, item.label.casefold(), item.id))


def list_choices():
    choices = discover()
    labels = [item.label for item in choices]
    return [dict(asdict(item), label=item.label if labels.count(item.label) == 1
                 else f"{item.label} ({item.id})") for item in choices]


def selected_outputs(settings):
    return {side: Output(**settings["outputs"][side]) for side in SIDES if side in settings["outputs"]}
