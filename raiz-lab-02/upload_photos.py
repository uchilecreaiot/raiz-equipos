#!/usr/bin/env python3
"""raiz-lab-02: upload the queued photos to every configured destination over HTTPS.

- Rouze (`/etc/raiz/rouze.env`): `POST /api/scans` on behalf of the scanner sensor (SENSOR_SCANNER).
- BioGrow (`/etc/raiz/biogrow.env`): `POST /api/scans`, photos only.

Each destination has its own queue (outbox/rouze/, outbox/biogrow/): capture.py links the photo
into every enabled one with a .json sidecar holding its capture time, so one destination being
down never holds back the other. upload-photos.timer retries whatever is left every 15 min.

A photo leaves a queue only after a 2xx. Network errors, 429 and 5xx keep it for the next run;
400/413/415/422 move it to outbox/<destination>_rejected/ with the reason; 401/403 stop that
destination without touching anything (wrong or revoked key).

    ./upload_photos.py           upload what is pending
    ./upload_photos.py --status  list pending and rejected photos per destination
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import biogrow_client
import rouze_client
from common import OUTBOX_DIR, setup_logging, single_instance
from https_client import AuthError, RejectedError, TransientError

log = logging.getLogger("photos")

SCANNER = "SCANNER"

Uploader = Callable[[Path, str | None], dict[str, Any]]


@dataclass(frozen=True)
class Destination:
    name: str
    upload: Uploader

    @property
    def queue_dir(self) -> Path:
        return OUTBOX_DIR / self.name

    @property
    def rejected_dir(self) -> Path:
        return OUTBOX_DIR / f"{self.name}_rejected"

    def pending(self) -> list[Path]:
        return sorted(self.queue_dir.glob("*.jpg"))

    def rejected(self) -> list[Path]:
        return sorted(self.rejected_dir.glob("*.jpg"))


def configured_destinations() -> list[Destination]:
    """Every destination with a settings file on this device."""
    destinations = []
    if rouze_client.CONFIG_PATH.exists():
        settings = rouze_client.Settings.load()
        sensor = settings.sensor_code(SCANNER)
        if sensor is None:
            log.error("no SENSOR_%s in %s: photos are not sent to Rouze", SCANNER, rouze_client.CONFIG_PATH)
        else:

            def upload_to_rouze(photo: Path, at: str | None) -> dict[str, Any]:
                return rouze_client.upload_scan(settings, photo, sensor, at)

            destinations.append(Destination("rouze", upload_to_rouze))
    biogrow = biogrow_client.Settings.load()
    if biogrow is not None:
        destinations.append(Destination("biogrow", partial(biogrow_client.upload_scan, biogrow)))
    return destinations


def sidecar(photo: Path) -> Path:
    return photo.with_suffix(".json")


def captured_at(photo: Path) -> str | None:
    try:
        return json.loads(sidecar(photo).read_text()).get("captured_at")
    except (OSError, json.JSONDecodeError):
        return None


def enqueue(photo: Path, taken_at: str, destinations: list[Destination]) -> None:
    """Put `photo` in every destination queue (hard links: no extra space) and delete the
    original. The sidecar goes first, so an uploader never sees a photo without its capture time."""
    for destination in destinations:
        destination.queue_dir.mkdir(parents=True, exist_ok=True)
        target = destination.queue_dir / photo.name
        sidecar(target).write_text(json.dumps({"captured_at": taken_at}))
        temporary = destination.queue_dir / f".{photo.name}.tmp"
        temporary.unlink(missing_ok=True)
        os.link(photo, temporary)
        os.replace(temporary, target)
    photo.unlink()


def set_aside(destination: Destination, photo: Path, reason: str) -> None:
    destination.rejected_dir.mkdir(parents=True, exist_ok=True)
    photo.rename(destination.rejected_dir / photo.name)
    if sidecar(photo).exists():
        sidecar(photo).rename(destination.rejected_dir / sidecar(photo).name)
    (destination.rejected_dir / f"{photo.stem}.reason.txt").write_text(reason + "\n")
    log.error("%s: %s rejected: %s", destination.name, photo.name, reason)


def upload_destination(destination: Destination) -> int:
    """Upload one destination's queue, oldest first. Returns how many photos are still pending."""
    for photo in destination.pending():
        try:
            destination.upload(photo, captured_at(photo))
        except RejectedError as error:
            set_aside(destination, photo, str(error))
            continue
        except AuthError as error:
            log.error("%s", error)
            break
        except TransientError as error:
            log.warning("%s: %s; retrying later", photo.name, error)
            break
        photo.unlink()
        sidecar(photo).unlink(missing_ok=True)
        log.info("%s: %s uploaded", destination.name, photo.name)
    remaining = len(destination.pending())
    if remaining:
        log.info("%s: photos still pending: %d", destination.name, remaining)
    return remaining


def upload_pending(destinations: list[Destination]) -> int:
    """Upload every destination's queue. Returns how many photos are still pending overall."""
    with single_instance("photos") as acquired:
        if not acquired:
            log.info("another run is already uploading photos")
            return 0
        return sum(upload_destination(destination) for destination in destinations)


def print_status(destinations: list[Destination]) -> None:
    for destination in destinations:
        pending, rejected = destination.pending(), destination.rejected()
        print(f"{destination.name}: pending {len(pending)}  rejected {len(rejected)}")
        for photo in pending:
            print("  pending ", photo.name)
        for photo in rejected:
            print("  rejected", photo.name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--status", action="store_true", help="list pending and rejected photos")
    args = parser.parse_args()
    setup_logging()
    destinations = configured_destinations()
    if not destinations:
        log.error("no destination configured (%s, %s)", rouze_client.CONFIG_PATH, biogrow_client.CONFIG_PATH)
        return 1
    if args.status:
        print_status(destinations)
        return 0
    return 0 if upload_pending(destinations) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
