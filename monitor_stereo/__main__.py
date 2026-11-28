import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
import time

from .devices import list_choices, selected_outputs
from .service import request, service


def observe(seconds):
    from .presence import read_power, scan_ddc

    outputs = selected_outputs(request("status")["settings"])
    devices = scan_ddc(outputs)
    if not devices:
        raise RuntimeError("DDC/CI could not match either selected monitor.")
    print("Turn both monitors on. Then switch each one off and back on, one at a time.",
          flush=True)
    states = {key: [] for key in devices}
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as pool:
        while time.monotonic() - start < seconds:
            readings = zip(devices, pool.map(read_power, devices.values()))
            for key, value in readings:
                if not states[key] or value != states[key][-1][0]:
                    states[key].append([value, 0])
                    print(f"{time.monotonic() - start:.1f}s  {key}: {value}", flush=True)
                states[key][-1][1] += 1
            time.sleep(0.6)
    found = set()
    for key, history in states.items():
        for index in range(1, len(history) - 1):
            value, samples = history[index]
            if (history[index - 1][0] == "on" and history[index + 1][0] == "on"
                    and value in {"off", "silent"} and samples >= 2):
                request("ddc", side=key, identity=devices[key], off_signal=value)
                found.add(key)
                break
    for side, monitor in outputs.items():
        result = "enabled" if side in found else "no confirmed off signal"
        print(f"{monitor.label}: {result}")


def main():
    parser = argparse.ArgumentParser(prog="monitor-stereo")
    sub = parser.add_subparsers(dest="action")
    for command in ("service", "status", "install", "uninstall", "activate", "pause", "outputs"):
        sub.add_parser(command)
    pair = sub.add_parser("pair")
    pair.add_argument("left")
    pair.add_argument("right")
    mode = sub.add_parser("mode")
    mode.add_argument("value", choices=["auto", "left", "right"])
    test = sub.add_parser("test")
    test.add_argument("side", choices=["left", "right", "center"])
    probe = sub.add_parser("ddc-test")
    probe.add_argument("--seconds", type=int, default=75)
    measure = sub.add_parser("measure")
    measure.add_argument("--level", type=int, choices=(-24, -15, -9), default=-15)
    measure.add_argument("--source")
    args = parser.parse_args()
    if args.action is None:
        from .ui import launch
        return launch()
    if args.action == "service":
        service()
    elif args.action == "status":
        print(json.dumps(request("status"), indent=2, ensure_ascii=False))
    elif args.action == "outputs":
        print(json.dumps(list_choices(), indent=2, ensure_ascii=False))
    elif args.action == "pair":
        request("outputs", left=args.left, right=args.right)
    elif args.action in ("install", "uninstall"):
        from . import setup
        getattr(setup, args.action)()
    elif args.action in ("activate", "pause"):
        request("enable", enabled=args.action == "activate")
    elif args.action == "mode":
        request("mode", mode=args.value)
    elif args.action == "test":
        from .measure import audition
        audition(args.side)
    elif args.action == "ddc-test":
        observe(max(8, args.seconds))
    elif args.action == "measure":
        from .measure import calibrate, microphones
        source = args.source or next((name for name, _ in microphones()), None)
        if source is None:
            raise RuntimeError("No microphone found.")
        print(json.dumps(calibrate(source, args.level), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        stderr = getattr(error, "stderr", None)
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        sys.exit((stderr or str(error)).strip())
