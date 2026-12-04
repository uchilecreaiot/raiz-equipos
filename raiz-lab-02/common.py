"""Shared helpers for the raiz-lab-02 scripts: paths, env files, logging and run locks."""

from __future__ import annotations

import fcntl
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

FIRMWARE = "raiz-lab-02/2.0"
BASE_DIR = Path(__file__).resolve().parent
#: Everything waiting to be sent: queued readings and photos survive reboots and outages.
OUTBOX_DIR = BASE_DIR / "outbox"


def read_env_file(path: Path) -> dict[str, str]:
    """Parse `KEY=value` lines. Comments, empty values and unfilled `<placeholders>` are skipped."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        if value and not value.startswith("<"):
            values[key.strip()] = value
    return values


def setup_logging() -> None:
    """Log to stderr without timestamps: journald adds them."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s %(name)s: %(message)s",
    )


@contextmanager
def single_instance(name: str) -> Iterator[bool]:
    """Yield True if this process holds the lock `name`, False if another one already does."""
    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    with open(OUTBOX_DIR / f".{name}.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
