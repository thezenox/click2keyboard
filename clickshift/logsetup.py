"""Logging setup.

A log file is not a nicety here. The GUI build has no console, and the whole
reason the previous version's mid-ride failures stayed unexplained is that its
output went to a console window that got closed. Everything is written to a
rotating file, always, from the first line.
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

LOG_NAME = "zwift_click_keys.log"
FORMAT = "%(asctime)s  %(levelname)-7s %(name)-22s %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"


def log_path(directory: Path) -> Path:
    return directory / LOG_NAME


def setup(directory: Path, level: str = "INFO") -> Optional[Path]:
    """Attach a rotating file handler (and a console handler if we have one).

    Returns the log file path, or ``None`` if it could not be opened.
    """
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    formatter = logging.Formatter(FORMAT, DATEFMT)

    target = log_path(directory)
    written: Optional[Path] = None
    try:
        file_handler = RotatingFileHandler(
            target, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(getattr(logging, level, logging.INFO))
        root.addHandler(file_handler)
        written = target
    except OSError:
        pass

    # A windowed (--noconsole) build has no usable stderr.
    if sys.stderr is not None:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler.setLevel(getattr(logging, level, logging.INFO))
        root.addHandler(stream_handler)

    # bleak is chatty at DEBUG and we rarely want its internals.
    logging.getLogger("bleak").setLevel(logging.INFO)
    return written


class CallbackHandler(logging.Handler):
    """Feeds formatted log lines to a callable, for the GUI's log pane.

    The callback is invoked from whichever thread logged, so it must be cheap
    and thread safe -- the GUI just appends to a deque.
    """

    def __init__(self, sink: Callable[[str, str], None], level: int = logging.INFO):
        super().__init__(level)
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._sink(record.levelname, self.format(record))
        except Exception:  # noqa: BLE001 -- logging must never raise
            pass
