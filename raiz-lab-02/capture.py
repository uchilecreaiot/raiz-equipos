#!/usr/bin/env python3
"""raiz-lab-02: photograph the rhizotron with the light on, rectify it to the frame and send it.

Run at 00, 03, … 21 h by raiz-capture.timer. Camera, relay and frame settings come from config.env
in this folder. The photo is queued for every configured destination (Rouze, BioGrow) with its
capture time and uploaded right away (upload_photos.py); whatever does not go out is retried by
upload-photos.timer.

    ./capture.py               capture, rectify and send
    ./capture.py --no-upload   capture and rectify only (the photo stays in photos/)
    ./capture.py --test-relay  turn the light on for 5 s and off again
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from common import BASE_DIR, read_env_file, setup_logging

log = logging.getLogger("capture")

PHOTOS_DIR = BASE_DIR / "photos"
LIGHT_WARMUP_SECONDS = 2
CAMERA_TIMEOUT_SECONDS = 30
TRUE_VALUES = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class CaptureConfig:
    relay_pin: int
    relay_active_low: bool
    width: int
    height: int
    quality: int
    #: Chosen on 2026-11-26 with glare_test.py: less burn from the LED reflection without
    #: darkening the rest ("low_contrast_ev_minus1").
    contrast: str
    ev: str
    #: Frame corners as fractions of the photo, clockwise from the top left ("x,y x,y x,y x,y").
    #: Empty: the photo is kept as the camera takes it. See rectify.py.
    rectify_corners: str
    #: Clockwise rotation applied after rectifying: 0, 90, 180 or 270.
    rectify_rotate: int

    @classmethod
    def load(cls, path: Path = BASE_DIR / "config.env") -> CaptureConfig:
        values = read_env_file(path)
        return cls(
            relay_pin=int(values.get("RELAY_PIN", "26")),
            relay_active_low=values.get("RELAY_ACTIVE_LOW", "0").lower() in TRUE_VALUES,
            width=int(values.get("CAM_WIDTH", "2592")),
            height=int(values.get("CAM_HEIGHT", "1944")),
            quality=int(values.get("CAM_QUALITY", "90")),
            contrast=values.get("CAM_CONTRAST", "0.8"),
            ev=values.get("CAM_EV", "-1"),
            rectify_corners=values.get("RECTIFY_CORNERS", ""),
            rectify_rotate=int(values.get("RECTIFY_ROTATE", "0")),
        )


class Relay:
    """The light relay (GPIO BCM 26, physical pin 37 by default)."""

    def __init__(self, pin: int, active_low: bool) -> None:
        from gpiozero import OutputDevice

        # One instance for the whole capture.
        self._device = OutputDevice(pin, active_high=not active_low, initial_value=False)
        self.pin = pin

    def set(self, on: bool) -> None:
        if on:
            self._device.on()
        else:
            self._device.off()
        log.info("relay GPIO %d %s", self.pin, "on" if on else "off")

    def close(self) -> None:
        # Only switch it off: neither gpiozero's close() nor setting the pin again. That extra
        # transition toggles some relay modules, which latch like a switch with memory, and leaves
        # the light on even though the logical state is "off".
        self.set(False)


def take_photo(relay: Relay, config: CaptureConfig) -> tuple[Path, datetime]:
    """Light on, capture, light off. Returns the photo and its capture time (with time zone)."""
    camera = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    if camera is None:
        raise RuntimeError("neither rpicam-still nor libcamera-still is installed")
    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    taken_at = datetime.now().astimezone().replace(microsecond=0)
    target = PHOTOS_DIR / f"{taken_at:%Y%m%dT%H%M%S%z}.jpg"
    relay.set(True)
    try:
        time.sleep(LIGHT_WARMUP_SECONDS)
        subprocess.run(  # noqa: S603 - fixed camera binary, arguments from config.env
            [
                camera,
                "--output",
                str(target),
                "--width",
                str(config.width),
                "--height",
                str(config.height),
                "--quality",
                str(config.quality),
                "--contrast",
                config.contrast,
                "--ev",
                config.ev,
                "--nopreview",
                "--timeout",
                "2500",
            ],
            check=True,
            timeout=CAMERA_TIMEOUT_SECONDS,
        )
    finally:
        relay.set(False)
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("the camera produced no photo")
    return target, taken_at


def rectify_in_place(photo: Path, config: CaptureConfig) -> None:
    """Replace the photo with its rectified, cropped and rotated version. On failure the original
    is kept: an unrectified photo is better than none."""
    if not config.rectify_corners:
        return
    import rectify
    from PIL import Image

    temporary = photo.with_suffix(".tmp.jpg")
    try:
        corners = rectify.parse_corners(config.rectify_corners)
        with Image.open(photo) as image:
            result = rectify.process(image, corners, config.rectify_rotate)
        result.save(temporary, quality=rectify.JPEG_QUALITY)
        os.replace(temporary, photo)
        log.info("rectified and rotated %d°: %dx%d", config.rectify_rotate, result.width, result.height)
    except Exception:
        temporary.unlink(missing_ok=True)
        log.exception("could not rectify; keeping the original")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--test-relay", action="store_true", help="light on for 5 s, then off")
    parser.add_argument("--no-upload", action="store_true", help="capture and rectify only")
    args = parser.parse_args()
    setup_logging()
    sys.dont_write_bytecode = True  # no __pycache__ next to the scripts

    config = CaptureConfig.load()
    relay = Relay(config.relay_pin, config.relay_active_low)
    try:
        relay.set(False)
        if args.test_relay:
            relay.set(True)
            time.sleep(5)
            return 0
        photo, taken_at = take_photo(relay, config)
    finally:
        # The light goes off before uploading: that may take a while and does not need it.
        relay.close()

    rectify_in_place(photo, config)
    log.info("photo %s (%d bytes)", photo.name, photo.stat().st_size)
    if args.no_upload:
        return 0

    import upload_photos

    destinations = upload_photos.configured_destinations()
    if not destinations:
        log.error("no destination configured: the photo stays in %s", PHOTOS_DIR)
        return 1
    upload_photos.enqueue(photo, taken_at.isoformat(), destinations)
    upload_photos.upload_pending(destinations)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("capture failed")
        sys.exit(1)
