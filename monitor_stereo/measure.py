from concurrent.futures import ThreadPoolExecutor
import subprocess
import time

import numpy as np

from .audio import BANDS, CORRECTION, RATE, stop
from .common import APP_NAME, SINK, STATE, pactl_list, run, write_json
from .service import request


START = int(0.35 * RATE)
STEP = int(1.15 * RATE)
SIDES = ("left", "right") * 3
LAST_MEASUREMENT = STATE / "measurement.json"


def microphones():
    sources = [(source["name"], source["description"]) for source in pactl_list("sources")
               if not source["name"].endswith(".monitor")]
    try:
        default = run("pactl", "get-default-source")
    except subprocess.SubprocessError:
        default = None
    return sorted(sources, key=lambda source: (source[0] != default, source[1].casefold()))


def sweep():
    t = np.arange(int(0.7 * RATE)) / RATE
    slope = np.log(8500 / 160) / (len(t) / RATE)
    wave = np.sin(2 * np.pi * 160 * np.expm1(slope * t) / slope)
    fade = int(0.025 * RATE)
    ramp = np.linspace(0, 1, fade) ** 2
    wave[:fade] *= ramp
    wave[-fade:] *= ramp[::-1]
    return wave


def sequence(probe, level=-15):
    if level not in (-24, -15, -9):
        raise ValueError("Invalid test level.")
    audio = np.zeros((START + STEP * len(SIDES), 2), dtype="<f4")
    for index, side in enumerate(SIDES):
        pos = START + index * STEP
        audio[pos:pos + len(probe), int(side == "right")] = probe * 10 ** (level / 20)
    return audio


def play(audio, sink=SINK):
    subprocess.run(
        ["paplay", "--raw", "--device", sink, "--rate", str(RATE), "--format", "float32le",
         "--channels", "2", "--channel-map", "front-left,front-right",
         "--client-name", APP_NAME, "--stream-name", "Monitor Test"],
        input=np.asarray(audio, dtype="<f4").tobytes(), capture_output=True, check=True,
        timeout=len(audio) / RATE + 6,
    )


def audition(side):
    if side not in ("left", "right", "center"):
        raise ValueError("Unknown playback test.")
    samples = sweep() * 0.0631
    silence = np.zeros_like(samples)
    play(np.column_stack((silence if side == "right" else samples,
                         silence if side == "left" else samples)))


def record(audio, source):
    process = subprocess.Popen(
        ["parec", "--raw", "--device", source, "--rate", str(RATE), "--format", "float32le",
         "--channels", "1", "--channel-map", "mono", "--latency-msec", "50",
         "--client-name", APP_NAME, "--stream-name", "Monitor Calibration"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        capture = pool.submit(process.communicate, timeout=len(audio) / RATE + 12)
        try:
            time.sleep(0.4)
            if process.poll() is not None:
                raise RuntimeError("Could not open the microphone.")
            play(audio)
            time.sleep(0.35)
        finally:
            stop(process)
        contents, _ = capture.result()
    return np.frombuffer(contents[:len(contents) // 4 * 4], dtype="<f4")


def rms(values):
    return float(np.sqrt(np.mean(np.square(values))))


def analyze(recording, probe):
    if len(recording) < START + STEP * (len(SIDES) - 1) + len(probe):
        raise RuntimeError("The recording was too short. Try again.")
    if not np.isfinite(recording).all() or np.max(np.abs(recording)) > 0.985:
        raise RuntimeError("The recording clipped. Try again at a lower input level.")

    size = 1 << (len(recording) + len(probe) - 1).bit_length()
    correlation = np.abs(np.fft.irfft(
        np.fft.rfft(recording, size) * np.fft.rfft(probe[::-1], size)
    )[len(probe) - 1:len(recording)])
    extent = min(int(1.6 * RATE), len(correlation) - (len(SIDES) - 1) * STEP)
    if extent <= 0:
        raise RuntimeError("The recording was incomplete.")
    interval = int(0.01 * RATE)
    smoothed = np.convolve(correlation, np.ones(interval) / interval, mode="same")
    scores = np.array([
        smoothed[idx * STEP:idx * STEP + extent] for idx in range(len(SIDES))
    ])
    scores /= np.maximum(np.max(scores, axis=1, keepdims=True), 1e-9)
    origin = int(np.argmax(np.sum(scores, axis=0)))
    quiet_windows = []
    for index in range(len(SIDES)):
        start = origin + index * STEP + len(probe) + int(0.15 * RATE)
        end = min(start + int(0.13 * RATE), len(recording))
        if end - start >= int(0.05 * RATE):
            quiet_windows.append(rms(recording[start:end]))
    noise = max(float(np.median(quiet_windows)), 1e-6) if quiet_windows else 1e-6
    positions = {"left": [], "right": []}
    bands = {"left": [], "right": []}
    window = np.hanning(len(probe))
    frequencies = np.fft.rfftfreq(len(probe), 1 / RATE)
    reference = np.fft.rfft(probe * window)
    band_masks = [(frequencies >= freq / np.sqrt(2)) & (frequencies <= freq * np.sqrt(2))
                  for freq in BANDS.values()]

    for index, side in enumerate(SIDES):
        expected = origin + STEP * index
        low = max(0, expected - int(0.075 * RATE))
        high = min(len(correlation), expected + int(0.075 * RATE))
        pos = low + int(np.argmax(correlation[low:high]))
        segment = recording[pos:pos + len(probe)]
        if len(segment) != len(probe) or rms(segment) < max(2 * noise, 3e-5):
            raise RuntimeError("A test signal was too quiet or there was too much background noise. "
                               "Check both monitors and try again.")
        similarity = correlation[pos] / (np.linalg.norm(probe) * np.linalg.norm(segment))
        if similarity < 0.08:
            raise RuntimeError("A test signal could not be identified. "
                               "Pause other playback and try again.")
        response = np.abs(np.fft.rfft(segment * window))
        band_levels = [
            20 * np.log10(max(np.linalg.norm(response[mask]), 1e-8) / np.linalg.norm(reference[mask]))
            for mask in band_masks
        ]
        bands[side].append(band_levels)
        positions[side].append((pos - index * STEP) * 1000 / RATE)

    if any(np.ptp(samples) > 8 for samples in positions.values()):
        raise RuntimeError("The measured delay was inconsistent. Try again.")
    response = {key: np.median(values, axis=0) for key, values in bands.items()}
    levels = {key: float(np.mean(values)) for key, values in response.items()}
    delays = {key: float(np.median(values)) for key, values in positions.items()}
    latency_limit = 50
    if abs(delays["left"] - delays["right"]) > latency_limit:
        raise RuntimeError(f"The delay difference exceeded {latency_limit} ms. Try again.")
    shapes = {key: response[key] - levels[key] for key in levels}
    target = np.minimum(shapes["left"], shapes["right"])
    values = {}
    for key in levels:
        values[key] = {
            **CORRECTION,
            "level": round(max(-24, min(levels.values()) - levels[key]), 1),
            "delay": round(max(delays.values()) - delays[key], 1),
            **dict(zip(BANDS, np.round(np.clip(target - shapes[key], -6, 0), 1).tolist())),
        }
    return {
        "levels": {key: round(value - max(levels.values()), 1) for key, value in levels.items()},
        "bands": {key: np.round(shape, 1).tolist() for key, shape in shapes.items()},
        "delays": {key: round(value - min(delays.values()), 1) for key, value in delays.items()},
        "corrections": values,
    }


def calibrate(source, level=-15):
    token = request("measure")
    try:
        deadline = time.monotonic() + 7
        while not request("status")["ready"]:
            if time.monotonic() > deadline:
                raise RuntimeError("The audio path is not ready.")
            time.sleep(0.2)
        probe = sweep()
        recording = record(sequence(probe, level), source)
        status = request("status")
        if not status["ready"] or status["mode"] != "split":
            raise RuntimeError("An audio output changed during calibration.")
        result = analyze(recording, probe)
        result["outputs"] = {side: item["id"] for side, item in status["settings"]["outputs"].items()}
        write_json(LAST_MEASUREMENT, result)
        return result
    finally:
        request("finish", token=token)
