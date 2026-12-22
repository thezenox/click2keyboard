"""Zwift Click -> keyboard shifter, command line version (Windows).

Connects to a Zwift Click over BLE and turns its two buttons into key presses
(default: numpad + / -), so you can shift gears in apps that do not support the
Click natively (TrainingPeaks Virtual, the local web bike trainer, ...).

This shares its entire BLE and key-handling core with the GUI
(`zwift_click_gui.py`), so both behave identically; the GUI just shows you what
is going on. Run that one unless you want this in a terminal.

    python zwift_click_keys.py
    python zwift_click_keys.py --up up --down down -v
"""
import argparse
import logging
import sys
import time

from clickshift import __version__, keys, logsetup
from clickshift.ble import ClickWorker, State
from clickshift.config import Config, data_dir
from clickshift.output import MODES, ShiftRouter

log = logging.getLogger("zwift-click")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Map Zwift Click buttons to key presses."
    )
    parser.add_argument("--mac", help="Click BLE address (pin one specific unit)")
    parser.add_argument("--up", help="key for the + button (default: num plus)")
    parser.add_argument("--down", help="key for the - button (default: num minus)")
    parser.add_argument(
        "--on", choices=["press", "release"],
        help="fire on button press (default) or release",
    )
    parser.add_argument(
        "--hold", type=int, metavar="MS",
        help="how long to hold the key down, in ms (default: 50)",
    )
    parser.add_argument(
        "--output", choices=list(MODES),
        help="send shifts as key presses, over the network (OpenBikeControl "
             "via WFTNP, ignores window focus), or both (default: keyboard)",
    )
    parser.add_argument(
        "--port", type=int, help="TCP port for the network output (default: 36866)"
    )
    parser.add_argument(
        "--list-keys", action="store_true", help="print the known key names and exit"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def main() -> int:
    args = build_parser().parse_args()

    if args.list_keys:
        for name in keys.key_names():
            print(name)
        return 0

    # The config file is shared with the GUI; command line flags win for this run.
    config = Config.load()
    if args.mac:
        config.address = args.mac
    if args.up:
        config.up_key = args.up
    if args.down:
        config.down_key = args.down
    if args.on:
        config.fire_on = args.on
    if args.hold is not None:
        config.hold_ms = args.hold
    if args.output:
        config.output_mode = args.output
    if args.port is not None:
        config.network_port = args.port
    if args.verbose:
        config.log_level = "DEBUG"
    config.auto_connect = True
    config.validated()

    log_file = logsetup.setup(data_dir(), config.log_level)

    router = ShiftRouter(config)
    router.start()
    worker = ClickWorker(config, on_shift=router.shift)

    log.info("Zwift Click shifter %s", __version__)
    log.info("output: %s", config.output_mode)
    if router.uses_keyboard():
        log.info("mapping: + -> %r, - -> %r (hold %d ms, on %s)",
                 config.up_key, config.down_key, config.hold_ms, config.fire_on)
    if log_file:
        log.info("log file: %s", log_file)
    log.info("Ctrl-C to quit")

    worker.start()
    previous = None
    try:
        while True:
            time.sleep(0.5)
            state = worker.snapshot().state
            if state is not previous:
                previous = state
                if state is State.STOPPED:
                    break
    except KeyboardInterrupt:
        print()
        log.info("bye")
    finally:
        worker.stop()
        router.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
