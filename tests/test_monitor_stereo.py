import unittest
from unittest.mock import patch

import numpy as np

from monitor_stereo.audio import CORRECTION, RATE, correction, graph
from monitor_stereo.common import SINK
from monitor_stereo.devices import Output, discover
from monitor_stereo.measure import SIDES, START, STEP, analyze, sweep
from monitor_stereo.presence import Power, select_outputs
from monitor_stereo.service import Router
from monitor_stereo.setup import profile_spec


class DiscoveryTests(unittest.TestCase):
    @patch("monitor_stereo.devices.find_connector", return_value="")
    def test_exposes_connected_ports_and_active_stereo_outputs(self, _connector):
        card = {"name": "alsa_card.example", "ports": {
            "hdmi-output-0": {"availability": "available", "profiles": ["output:hdmi-stereo"],
                              "properties": {"device.product.name": "Display A"}},
            "hdmi-output-1": {"availability": "available", "profiles": ["output:hdmi-stereo-extra1"],
                              "properties": {"device.product.name": "Display B"}},
            "hdmi-output-2": {"availability": "not available", "profiles": ["output:hdmi-stereo-extra2"]},
        }}
        sinks = [
            {"name": "alsa_output.example.hdmi-stereo", "active_port": "hdmi-output-0",
             "channel_map": "front-left,front-right"},
            {"name": "alsa_output.dock", "description": "Dock", "channel_map": "front-left,front-right"},
            {"name": SINK, "channel_map": "front-left,front-right"},
        ]
        outputs = {item.id: item for item in discover([card], sinks)}
        self.assertEqual(set(outputs), {"alsa_card.example/hdmi-output-0",
                                       "alsa_card.example/hdmi-output-1", "alsa_output.dock"})
        self.assertEqual(outputs["alsa_card.example/hdmi-output-1"].sink,
                         "alsa_output.example.hdmi-stereo-extra1")

    def test_combined_profile_keeps_existing_capture_mapping(self):
        stock = "[Mapping hdmi-stereo]\n[Mapping hdmi-stereo-extra1]\n[Mapping analog-stereo]\n"
        panels = [Output("a", "Display A", "first", mapping="hdmi-stereo"),
                  Output("b", "Display B", "second", mapping="hdmi-stereo-extra1")]
        profile, contents = profile_spec(stock, "output:hdmi-stereo+input:analog-stereo", panels)
        self.assertIn(f"[Profile {profile}]", contents)
        self.assertIn("output-mappings = hdmi-stereo hdmi-stereo-extra1", contents)
        self.assertIn("input-mappings = analog-stereo", contents)


class RoutingTests(unittest.TestCase):
    def test_availability_and_manual_modes(self):
        self.assertEqual(select_outputs({"left", "right"}, "auto"), {"left", "right"})
        self.assertEqual(select_outputs({"right"}, "auto"), {"right"})
        self.assertEqual(select_outputs({"right"}, "left"), set())
        self.assertEqual(select_outputs({"left", "right"}, "right"), {"right"})
        self.assertEqual(select_outputs(set(), "auto"), set())

    def test_solo_keeps_separate_channels(self):
        config = graph(None, CORRECTION)
        self.assertEqual(config["inputs"], ["left:In", "right:In"])
        self.assertEqual(config["outputs"], ["left:Out", "right:Out"])

    def test_split_uses_only_selected_input(self):
        for side in ("left", "right"):
            config = graph(side, {**CORRECTION, "delay": 4, "mid": 3})
            self.assertEqual(config["inputs"], ["left:In", "right:In"])
            self.assertEqual(config["outputs"], ["out_l:Out", "out_r:Out"])
            used_inputs = {link["output"] for link in config["links"]}
            self.assertEqual(used_inputs & {"left:Out", "right:Out"}, {f"{side}:Out"})

    def test_power_requires_confirmed_repeated_off_state(self):
        power = Power()
        for state in ("on", "silent", "unknown", "off", "silent"):
            power.update(state, "silent")
            self.assertFalse(power.is_off)
        power.update("silent", "silent")
        self.assertTrue(power.is_off)
        power.update("on", "silent")
        self.assertFalse(power.is_off)

    def test_rejects_non_finite_values_and_excessive_delay(self):
        for values in ({"delay": 200}, {"bass": float("nan")}, {"level": 3}):
            with self.assertRaises(ValueError):
                correction(values)

    @patch("monitor_stereo.service.read_json")
    def test_reclaims_its_fallback_after_restart_but_respects_new_selection(self, read):
        read.side_effect = [{}, {}, {"expected": "fallback", "previous": "preferred"}]
        router = Router()
        self.addCleanup(router.pool.shutdown)
        router.track_default("fallback", {"fallback": {}, SINK: {}})
        self.assertTrue(router.default_claim)
        self.assertEqual(router.previous, "preferred")
        with patch.object(router, "save_route") as save:
            router.track_default("manual", {"manual": {}, SINK: {}})
            self.assertFalse(router.default_claim)
            save.assert_called_once_with(None)


class MeasurementTests(unittest.TestCase):
    def recording(self, missing=None):
        probe = sweep()
        random = np.random.default_rng(413)
        lead = RATE // 2
        mic = random.normal(0, 0.001, lead + START + STEP * (len(SIDES) + 1))
        mic[:4800] += random.normal(0, 0.1, 4800)
        for index, side in enumerate(SIDES):
            if side == missing:
                continue
            gain = 0.12 if side == "left" else 0.06
            pos = lead + START + STEP * index + (336 if side == "right" else 0)
            mic[pos:pos + len(probe)] += probe * gain
        return mic, probe

    def test_proposes_relative_level_and_delay_with_startup_noise(self):
        mic, probe = self.recording()
        result = analyze(mic, probe)
        values = result["corrections"]
        self.assertAlmostEqual(values["left"]["level"], -6, delta=0.2)
        self.assertAlmostEqual(values["right"]["level"], 0, delta=0.2)
        self.assertAlmostEqual(values["left"]["delay"], 7, delta=0.2)
        self.assertAlmostEqual(values["right"]["delay"], 0, delta=0.2)

    def test_missing_monitor_is_not_calibrated_as_quiet(self):
        mic, probe = self.recording(missing="right")
        with self.assertRaises(RuntimeError):
            analyze(mic, probe)


if __name__ == "__main__":
    unittest.main()
