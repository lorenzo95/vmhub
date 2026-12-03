from __future__ import annotations

import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from gi.repository import GLib

from .. import settings

Progress = Callable[[str], None]


def run_async(
    work: Callable[[Progress], Any],
    *,
    on_progress: Callable[[str], None] | None = None,
    on_done: Callable[[Any], None] | None = None,
    on_error: Callable[[BaseException], None] | None = None,
) -> None:
    def emit_progress(message: str) -> None:
        if on_progress is not None:
            GLib.idle_add(on_progress, message)

    def worker() -> None:
        try:
            result = work(emit_progress)
        except BaseException as exc:  # noqa: BLE001
            if on_error is not None:
                GLib.idle_add(on_error, exc)
            else:
                GLib.idle_add(_default_error, exc)
            return
        if on_done is not None:
            GLib.idle_add(on_done, result)

    threading.Thread(target=worker, name="vmhub-task", daemon=True).start()


def _default_error(exc: BaseException) -> bool:
    import sys

    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return False
    print(f"vmhub: {exc}", file=sys.stderr)
    return False


def describe(exc: BaseException) -> str:
    if isinstance(exc, BaseException) and exc.__traceback__ is not None:
        frames = traceback.extract_tb(exc.__traceback__)
        if frames:
            last = frames[-1]
            return f"{exc}  ({last.filename.split('/')[-1]}:{last.lineno})"
    return str(exc)


def failure_log_path() -> Path:
    """The text log GUI task failures are appended to.

    Beside settings.toml, so VMHUB_CONFIG -- and the test sandbox --
    redirects it along with everything else.
    """
    return settings.config_path().with_name("vmhub.log")


def log_failure(label: str, exc: BaseException) -> None:
    """Append a failed task to the text log. Never raises.

    The error dialog is transient and its text could not be selected,
    so without a file the only record of a failure was a screenshot.
    """
    try:
        path = failure_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the log bounded: past ~1 MB, start a new one and keep the
        # previous as .1.
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_name(path.name + ".1"))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        context = f" [{label}]" if label else ""
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp}{context} {describe(exc)}\n")
    except OSError:
        pass
