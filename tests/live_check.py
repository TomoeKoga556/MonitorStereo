from concurrent.futures import ThreadPoolExecutor
import shutil
import subprocess
import time

import numpy as np

from monitor_stereo.audio import RATE, stop
from monitor_stereo.common import SINK, pactl_list, run
from monitor_stereo.devices import selected_outputs
from monitor_stereo.measure import play
from monitor_stereo.service import request


def wait(check, message, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(0.2)
    raise AssertionError(message)


def wait_mode(mode, ready=True):
    def check():
        status = request("status")
        return status["mode"] == mode and status["ready"] == ready
    wait(check, f"Mode {mode!r} did not activate.")


def amplitude(samples, frequency):
    phase = 2 * np.pi * frequency * np.arange(len(samples)) / RATE
    return np.abs(np.exp(1j * phase) @ samples) * 2 / len(samples)


def microphones_off():
    return all(not ("Monitor Calibration" in value["properties"].get("media.name", ""))
               for value in pactl_list("source-outputs"))


def digital_signals(monitors):
    time_axis = np.arange(RATE) / RATE
    frequencies = 330, 690
    signal = np.column_stack([0.035 * np.sin(2 * np.pi * f * time_axis) for f in frequencies])
    signal *= np.hanning(len(signal))[:, None]
    recordings = {
        monitor.id: subprocess.Popen(
            ["parec", "--raw", "--device", monitor.sink + ".monitor", "--rate", str(RATE),
             "--format", "float32le", "--channels", "2", "--latency-msec", "40"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for monitor in monitors
    }
    with ThreadPoolExecutor(max_workers=len(recordings)) as pool:
        futures = {key: pool.submit(process.communicate, timeout=7)
                   for key, process in recordings.items()}
        try:
            time.sleep(0.3)
            play(signal)
            time.sleep(0.2)
        finally:
            for process in recordings.values():
                stop(process)
        results = {}
        for key, future in futures.items():
            raw, _ = future.result()
            samples = np.frombuffer(raw, dtype="<f4").reshape((-1, 2))
            results[key] = np.array([amplitude(samples, freq) for freq in frequencies])
        return results


def check_split(outputs):
    strength = digital_signals(outputs)
    for index, monitor in enumerate(outputs):
        actual = strength[monitor.id]
        assert np.all(actual[index] > 0.001), actual
        assert np.all(actual[1 - index] < actual[index] / 30), actual
    print("Stereo split: each channel reached its assigned monitor.", flush=True)


def check_solo(monitor):
    actual = digital_signals([monitor])[monitor.id]
    desired = np.diag(actual)
    assert np.all(desired > 0.001), actual
    assert actual[1, 0] < desired[0] / 30 and actual[0, 1] < desired[1] / 30, actual
    print(f"{monitor.label}: both stereo channels reached the single monitor.", flush=True)


def set_dpms(state, monitor):
    connector = monitor.connector.split("-", 1)[1]
    if run("hyprctl", "dispatch", "dpms", state, connector) != "ok":
        raise RuntimeError(f"Hyprland could not switch {connector}.")


def stream_target():
    stream = next((item for item in pactl_list("sink-inputs")
                   if item["properties"].get("media.name") == "Monitor Stereo Test"), None)
    if not stream:
        return None
    return next((sink["name"] for sink in pactl_list("sinks") if stream["sink"] == sink["index"]), None)


def check_fallback(outputs, alt):
    player = subprocess.Popen(
        ["paplay", "--raw", "--rate", str(RATE), "--format", "float32le", "--channels", "2",
         "--stream-name", "Monitor Stereo Test", "/dev/zero"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        wait(lambda: stream_target() == SINK, "The test stream did not use Monitor Stereo.")
        try:
            for monitor in outputs:
                set_dpms("off", monitor)
            wait_mode("idle", ready=False)
            wait(lambda: stream_target() == alt, "The test stream did not switch to the system output.")
        finally:
            for monitor in outputs:
                set_dpms("on", monitor)
        wait_mode("split")
        wait(lambda: stream_target() == SINK, "The test stream did not return to the stereo pair.")
        print("The test stream followed the fallback output and returned to the pair.", flush=True)
        run("pactl", "set-default-sink", alt)
        time.sleep(1.5)
        assert run("pactl", "get-default-sink") == alt
        print("A manually selected system output stayed active.", flush=True)
    finally:
        stop(player)
        request("enable", enabled=True)


def main():
    initial = request("status")["settings"]
    pair = selected_outputs(initial)
    if len(pair) != 2:
        raise RuntimeError("Configure a monitor pair first.")
    left, right = outputs = tuple(pair.values())
    try:
        request("enable", enabled=True)
        request("mode", mode="auto")
        wait_mode("split")
        check_split(outputs)
        request("mode", mode="right")
        wait_mode("right")
        check_solo(right)
        request("mode", mode="auto")
        wait_mode("split")
        if shutil.which("hyprctl") and all(item.connector for item in outputs):
            for side, active, inactive in (("left", left, right), ("right", right, left)):
                try:
                    set_dpms("off", inactive)
                    wait_mode(side)
                    check_solo(active)
                finally:
                    set_dpms("on", inactive)
                wait_mode("split")
            names = {SINK, *(item.sink for item in outputs)}
            alt = next((item["name"] for item in pactl_list("sinks") if item["name"] not in names), None)
            if alt:
                check_fallback(outputs, alt)
        request("enable", enabled=False)
        wait_mode("idle", ready=False)
        wait(lambda: run("pactl", "get-default-sink") != SINK, "The system output did not resume.")
        request("enable", enabled=True)
        wait_mode("split")
        assert microphones_off()
        print("Pause, resume, and microphone cleanup verified.", flush=True)
    finally:
        request("mode", mode=initial["mode"])
        request("enable", enabled=initial["enabled"])


if __name__ == "__main__":
    main()
