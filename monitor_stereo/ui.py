from concurrent.futures import ThreadPoolExecutor
import subprocess

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from .audio import CORRECTION, LIMITS
from .common import APP_ID, APP_NAME, SIDES, SINK, read_json
from .devices import list_choices
from .measure import LAST_MEASUREMENT, audition, calibrate, microphones
from .service import request
from .setup import install


MODES = ("auto", "left", "right")
MODE_TITLES = {
    "split": "Stereo pair active",
    "left": "Left monitor playing both channels",
    "right": "Right monitor playing both channels",
    "idle": "System output active",
}
CONTROL_TITLES = {
    "level": "Level", "bass": "Bass", "mid": "Midrange",
    "treble": "Treble", "delay": "Delay",
}


def box(vertical=False, spacing=12):
    orientation = Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL
    return Gtk.Box(orientation=orientation, spacing=spacing)


def button(label, callback, suggested=False):
    widget = Gtk.Button(label=label)
    widget.connect("clicked", callback)
    if suggested:
        widget.add_css_class("suggested-action")
    return widget


def dropdown(items):
    widget = Gtk.DropDown.new_from_strings(items)
    widget.set_valign(Gtk.Align.CENTER)
    return widget


def row_with(group, title, widget, subtitle=None):
    row = Adw.ActionRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    row.add_suffix(widget)
    group.add(row)
    return row


class Window(Adw.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title=APP_NAME, default_width=790, default_height=790)
        self.executor = ThreadPoolExecutor(max_workers=2)
        self.busy = False
        self.updating = False
        self.querying = False
        self.dirty = False
        self.closed = False
        self.status = {}
        self.mics = []
        self.measurement = read_json(LAST_MEASUREMENT, None)
        self.sliders = {}
        self.monitor_rows = {}
        self.output_selectors = {}
        self.output_ids = [None]
        self.saved_pair = {}
        self.test_buttons = []

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        self.toasts = Adw.ToastOverlay()
        toolbar.set_content(self.toasts)
        self.set_content(toolbar)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.toasts.set_child(scroll)
        clamp = Adw.Clamp(maximum_size=1000, tightening_threshold=760)
        scroll.set_child(clamp)
        content = box(True, 22)
        for side in ("top", "bottom", "start", "end"):
            getattr(content, f"set_margin_{side}")(20)
        clamp.set_child(content)
        self.build_overview(content)
        self.build_outputs(content)
        self.build_monitors(content)
        self.build_measurement(content)
        self.update_measurement()
        self.background(microphones, self.set_mics, quiet=True)
        self.background(list_choices, self.set_output_choices, quiet=True)
        self.refresh()
        self.refresh_id = GLib.timeout_add(1100, self.refresh)
        self.connect("close-request", self.close_window)

    def close_window(self, _window):
        self.closed = True
        GLib.source_remove(self.refresh_id)
        self.executor.shutdown(wait=False, cancel_futures=True)
        return False

    def build_overview(self, content):
        overview = Adw.PreferencesGroup()
        self.summary = Adw.ActionRow(title="Connecting to the audio service…")
        self.power = button("Pause", self.toggle)
        self.power.set_valign(Gtk.Align.CENTER)
        self.choose_default = button("Set as default",
                                     lambda _button: self.action(lambda: request("enable", enabled=True)))
        self.choose_default.set_visible(False)
        self.choose_default.set_valign(Gtk.Align.CENTER)
        self.summary.add_suffix(self.choose_default)
        self.summary.add_suffix(self.power)
        overview.add(self.summary)
        self.mode = dropdown(["Automatic", "Left only", "Right only"])
        self.mode.connect("notify::selected", self.mode_changed)
        row_with(overview, "Playback", self.mode, "A single active monitor plays both stereo channels.")
        self.setup_button = button("Set up service", self.setup_background, suggested=True)
        self.setup_button.set_valign(Gtk.Align.CENTER)
        self.setup_row = row_with(overview, "Background service", self.setup_button,
                                  "Start automatically when you sign in.")
        content.append(overview)

    def setup_background(self, _button):
        def installed(_result):
            self.toast("Background service installed and set to start automatically.")
            self.refresh()

        self.action(install, installed)

    def build_outputs(self, content):
        group = Adw.PreferencesGroup()
        self.output_row = Adw.ExpanderRow(title="Monitor outputs", subtitle="Choose two stereo outputs")
        group.add(self.output_row)
        for side in SIDES:
            selector = dropdown(["Select an output"])
            selector.set_hexpand(True)
            selector.connect("notify::selected", lambda *_: self.set_sensitive_states())
            row = Adw.ActionRow(title=f"{side.title()} output")
            row.add_suffix(selector)
            self.output_row.add_row(row)
            self.output_selectors[side] = selector
        actions = Adw.ActionRow()
        refresh = button("Refresh", lambda _: self.background(list_choices, self.set_output_choices))
        self.apply_outputs = button("Use these outputs", self.choose_outputs, suggested=True)
        for widget in (refresh, self.apply_outputs):
            widget.set_valign(Gtk.Align.CENTER)
            actions.add_suffix(widget)
        self.output_row.add_row(actions)
        content.append(group)

    def set_output_choices(self, choices):
        self.output_ids = [None, *(item["id"] for item in choices)]
        model = Gtk.StringList.new(["Select an output", *(item["label"] for item in choices)])
        for selector in self.output_selectors.values():
            selector.set_model(model)
        self.sync_output_pair()

    def sync_output_pair(self):
        for side, selector in self.output_selectors.items():
            identifier = self.saved_pair.get(side)
            selector.set_selected(self.output_ids.index(identifier) if identifier in self.output_ids else 0)
        self.set_sensitive_states()

    def chosen_pair(self):
        return {side: self.output_ids[index] if (index := selector.get_selected()) < len(self.output_ids) else None
                for side, selector in self.output_selectors.items()}

    def choose_outputs(self, _button):
        selections = self.chosen_pair()

        def selected(_response):
            self.dirty = False
            self.output_row.set_expanded(False)
            self.toast("Monitor outputs saved.")
            self.refresh()

        self.action(lambda: request("outputs", **selections), selected)

    def build_monitors(self, content):
        cards = box(spacing=16)
        cards.set_homogeneous(True)
        content.append(cards)
        for side in SIDES:
            group = Adw.PreferencesGroup(title=side.title())
            cards.append(group)
            status = Adw.ActionRow(title="Select an output")
            status.set_use_markup(False)
            icon = Gtk.Image.new_from_icon_name("audio-speakers-symbolic")
            status.add_prefix(icon)
            group.add(status)
            self.monitor_rows[side] = status
            self.sliders[side] = {}
            for name, (low, high) in LIMITS.items():
                step = 0.1 if name == "delay" else 0.5
                scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, step)
                scale.set_size_request(85, -1)
                scale.set_hexpand(True)
                scale.set_valign(Gtk.Align.CENTER)
                scale.set_value(0)
                value = Gtk.Label(width_chars=8, xalign=1)
                value.add_css_class("numeric")
                suffix = box(spacing=4)
                suffix.append(scale)
                suffix.append(value)
                row_with(group, CONTROL_TITLES[name], suffix)
                scale.set_tooltip_text(CONTROL_TITLES[name])
                scale.connect("value-changed", self.slider_changed, name, value)
                self.slider_changed(scale, name, value, initial=True)
                self.sliders[side][name] = scale

        controls = box()
        self.reset = button("Reset", self.reset_controls)
        self.apply = button("Apply", self.apply_controls, suggested=True)
        controls.append(self.reset)
        controls.append(self.apply)
        filler = Gtk.Box(hexpand=True)
        controls.append(filler)
        for label, side in (("Test left", "left"), ("Center", "center"), ("Test right", "right")):
            test = button(label, lambda _button, key=side: self.action(lambda: audition(key)))
            self.test_buttons.append(test)
            controls.append(test)
        content.append(controls)

    def build_measurement(self, content):
        group = Adw.PreferencesGroup(
            title="Calibration",
            description="Place the microphone at your listening position and pause other playback.",
        )
        self.mic_select = dropdown(["Looking for microphones…"])
        row_with(group, "Microphone", self.mic_select)
        self.level_select = dropdown(["Quiet", "Normal", "Loud"])
        self.level_select.set_selected(1)
        row_with(group, "Test signal", self.level_select)
        measure = button("Start calibration", self.start_measurement)
        measure.set_valign(Gtk.Align.CENTER)
        self.measure_button = measure
        self.measure_row = row_with(group, "Measure level, tone and delay", measure)
        self.use_measurement = button("Load suggestion", self.load_measurement)
        self.use_measurement.set_valign(Gtk.Align.CENTER)
        self.result_row = row_with(group, "Last measurement", self.use_measurement)
        self.frequency_row = Adw.ActionRow(title="Bass · Midrange · Treble (relative)")
        group.add(self.frequency_row)
        content.append(group)

    def background(self, work, success, quiet=False, finish=None, failure=None):
        future = self.executor.submit(work)

        def done():
            if self.closed:
                return GLib.SOURCE_REMOVE
            try:
                result = future.result()
            except Exception as error:
                stderr = getattr(error, "stderr", None)
                if isinstance(stderr, bytes):
                    stderr = stderr.decode(errors="replace")
                if not quiet:
                    self.toast((stderr or str(error)).strip())
                if finish:
                    finish()
                if failure:
                    failure()
            else:
                if finish:
                    finish()
                success(result)
            return GLib.SOURCE_REMOVE

        future.add_done_callback(lambda _future: GLib.idle_add(done))

    def toast(self, message):
        self.toasts.add_toast(Adw.Toast(title=message, timeout=5))

    def refresh(self):
        if not self.querying:
            self.querying = True
            self.background(lambda: request("status"), self.render, quiet=True,
                            finish=self.query_done, failure=self.show_disconnected)
        return GLib.SOURCE_CONTINUE

    def query_done(self):
        self.querying = False

    def show_disconnected(self):
        self.status = {}
        self.summary.set_title("Background service unavailable")
        self.summary.set_subtitle("Set it up below to enable audio routing.")
        self.setup_row.set_subtitle("Install and start the service for your user account.")
        self.setup_button.set_label("Set up service")
        self.set_sensitive_states()

    def render(self, status):
        first = not self.status
        self.status = status
        self.setup_row.set_subtitle("Running independently of this window.")
        self.setup_button.set_label("Set up again")
        self.updating = True
        settings = status["settings"]
        enabled, ready = settings["enabled"], status["ready"]
        self.mode.set_selected(MODES.index(settings["mode"]))
        self.summary.set_title(MODE_TITLES[status["mode"]] if enabled else "Paused")
        sink_selected = status["default"] == SINK
        if ready and sink_selected:
            subtitle = "Monitor-Stereo is the default output."
        elif ready:
            subtitle = "Another system output is selected."
        elif enabled and status["mode"] != "idle":
            subtitle = "Connecting the audio outputs."
        else:
            subtitle = "Playback follows your system settings."
        self.summary.set_subtitle(subtitle)
        self.power.set_label("Pause" if enabled else "Enable")
        self.choose_default.set_visible(ready and not sink_selected)
        outputs = settings["outputs"]
        pair = {side: item["id"] for side, item in outputs.items()}
        if first or self.saved_pair != pair:
            self.saved_pair = pair
            self.sync_output_pair()
            if not pair:
                self.output_row.set_expanded(True)
            self.update_measurement()
        if pair:
            self.output_row.set_subtitle(" / ".join(outputs[side]["name"] for side in SIDES))
        for side in SIDES:
            monitor = outputs.get(side, {})
            state = status["monitors"].get(side, {})
            availability = "Ready" if state.get("available") else "Unavailable"
            ddc = "Power button detection" if state.get("ddc") else "Manual power selection"
            row = self.monitor_rows[side]
            row.set_title(monitor.get("name", "Select an output"))
            connector = monitor.get("connector", "").split("-", 1)[-1] or monitor.get("port")
            row.set_subtitle(" · ".join(filter(None, (connector, availability, ddc))) if monitor else "")
        if not self.dirty:
            self.set_controls(settings["corrections"], dirty=False)
        self.updating = False
        self.set_sensitive_states()

    def set_sensitive_states(self):
        if not hasattr(self, "measure_button"):
            return
        unlocked = bool(self.status) and not self.busy and not self.status.get("calibrating")
        ready = self.status.get("ready", False)
        pair = self.chosen_pair()
        choice = all(pair.values()) and len(set(pair.values())) == len(SIDES)
        self.apply_outputs.set_sensitive(unlocked and choice and pair != self.saved_pair)
        self.setup_button.set_sensitive(not self.busy and not self.status.get("calibrating"))
        self.power.set_sensitive(unlocked)
        self.choose_default.set_sensitive(unlocked)
        self.mode.set_sensitive(unlocked)
        self.measure_button.set_sensitive(unlocked and ready and self.status.get("mode") == "split" and bool(self.mics))
        self.apply.set_sensitive(unlocked and self.dirty)
        self.reset.set_sensitive(unlocked)
        for test in self.test_buttons:
            test.set_sensitive(unlocked and ready)
        self.use_measurement.set_sensitive(unlocked and self.has_measurement())
        self.mic_select.set_sensitive(not self.busy and bool(self.mics))
        self.level_select.set_sensitive(not self.busy)

    def action(self, work, success=None):
        if self.busy:
            return
        self.busy = True
        self.set_sensitive_states()
        self.background(work, success or (lambda _value: self.refresh()), finish=self.action_done)

    def action_done(self):
        self.busy = False
        self.measure_row.set_subtitle("")
        self.set_sensitive_states()
        self.refresh()

    def toggle(self, _button):
        enabled = self.status["settings"]["enabled"]
        self.action(lambda: request("enable", enabled=not enabled))

    def mode_changed(self, drop, _property):
        if not self.updating and self.status:
            mode = MODES[drop.get_selected()]
            self.action(lambda: request("mode", mode=mode))

    def set_controls(self, values, dirty):
        was_updating = self.updating
        self.updating = True
        for key, controls in self.sliders.items():
            for name, scale in controls.items():
                scale.set_value(values[key][name])
        self.updating = was_updating
        self.dirty = dirty
        self.set_sensitive_states()

    def slider_changed(self, scale, name, value, initial=False):
        unit = "ms" if name == "delay" else "dB"
        value.set_text(f"{scale.get_value():.1f} {unit}")
        if not self.updating and not initial:
            self.dirty = True
            self.set_sensitive_states()

    def reset_controls(self, _button):
        self.set_controls(dict.fromkeys(self.sliders, CORRECTION), dirty=True)

    def apply_controls(self, _button):
        values = {key: {name: scale.get_value() for name, scale in controls.items()}
                  for key, controls in self.sliders.items()}

        def applied(_response):
            self.dirty = False
            self.set_sensitive_states()
            self.toast("Speaker settings saved.")

        self.action(lambda: request("corrections", values=values), applied)

    def set_mics(self, sources):
        self.mics = sources
        self.mic_select.set_model(Gtk.StringList.new([label for _, label in sources] or ["No microphones found"]))
        if sources:
            self.mic_select.set_selected(0)
        self.set_sensitive_states()

    def start_measurement(self, _button):
        source = self.mics[self.mic_select.get_selected()][0]
        level = (-24, -15, -9)[self.level_select.get_selected()]
        self.measure_row.set_subtitle("Playing test signals. This takes about 10 seconds.")

        def finished(result):
            self.measurement = result
            self.update_measurement()
            self.toast("Measurement complete. You can load the suggested corrections.")

        self.action(lambda: calibrate(source, level), finished)

    def update_measurement(self):
        self.frequency_row.set_visible(self.has_measurement())
        if not self.has_measurement():
            self.result_row.set_subtitle("No measurement for this pair yet.")
        else:
            left, right = ("left", "right")
            levels, delays = self.measurement["levels"], self.measurement["delays"]
            self.result_row.set_subtitle(
                f"Left {levels[left]:.1f} dB · {delays[left]:.1f} ms    "
                f"Right {levels[right]:.1f} dB · {delays[right]:.1f} ms"
            )
            bands = self.measurement["bands"]
            shapes = {key: " / ".join(f"{band:+.1f}" for band in bands[key]) for key in bands}
            self.frequency_row.set_subtitle(f"Left {shapes[left]} dB    Right {shapes[right]} dB")
        self.set_sensitive_states()

    def has_measurement(self):
        return bool(self.measurement) and self.measurement.get("outputs") == self.saved_pair

    def load_measurement(self, _button):
        if self.has_measurement():
            self.set_controls(self.measurement["corrections"], dirty=True)
            self.toast("Suggestion loaded. Select Apply to use it.")


class Application(Adw.Application):
    def do_activate(self):
        window = self.get_active_window() or Window(self)
        window.present()


def launch():
    return Application(application_id=APP_ID).run([])
