#!/usr/bin/env python3
"""raiz-lab-02: compare light and camera settings to reduce the glare on the rhizotron glass.

Takes one photo per setting, rectifies it like capture.py (corners and rotation from config.env)
and measures the glare inside the frame: % of burned (>=250) and nearly burned (>=235) pixels. It
also builds an exposure fusion (base + ev_minus2) and a contact sheet to compare by eye. Nothing is
sent anywhere: everything stays in tests/glare_<date>/ (results.csv, contact_sheet.jpg, photos).

    ./glare_test.py                  full series (~1.5 min)
    ./glare_test.py --only base light_off
    ./glare_test.py --list
"""

from __future__ import annotations

import argparse
import csv
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import rectify
from capture import CaptureConfig, Relay
from common import BASE_DIR, setup_logging
from PIL import Image, ImageDraw, ImageFont


@dataclass(frozen=True)
class Setting:
    name: str
    light: bool
    warmup_seconds: int
    camera_args: list[str] = field(default_factory=list)


SETTINGS = [
    Setting("base", True, 2),
    Setting("ev_minus1", True, 2, ["--ev", "-1"]),
    Setting("ev_minus2", True, 2, ["--ev", "-2"]),
    Setting("metering_average", True, 2, ["--metering", "average"]),
    Setting("metering_spot", True, 2, ["--metering", "spot"]),
    Setting("manual_8ms_gain1", True, 2, ["--shutter", "8000", "--gain", "1"]),
    Setting("manual_16ms_gain1", True, 2, ["--shutter", "16000", "--gain", "1"]),
    Setting("low_contrast_ev_minus1", True, 2, ["--contrast", "0.8", "--ev", "-1"]),  # in use
    Setting("warmup_10s", True, 10),
    Setting("light_off", False, 0),
    Setting("light_off_ev_plus1", False, 0, ["--ev", "1"]),
]
FUSION_NAME = "fusion_base_ev_minus2"
FUSION_SOURCES = ("base", "ev_minus2")
FONT_PATH = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


def capture(path: Path, config: CaptureConfig, camera_args: list[str]) -> None:
    camera = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    if camera is None:
        raise RuntimeError("neither rpicam-still nor libcamera-still is installed")
    subprocess.run(  # noqa: S603 - fixed camera binary, arguments from config.env
        [
            camera,
            "--output",
            str(path),
            "--width",
            str(config.width),
            "--height",
            str(config.height),
            "--quality",
            str(config.quality),
            "--nopreview",
            "--timeout",
            "2500",
            *camera_args,
        ],
        check=True,
        timeout=40,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def metrics(image: Image.Image) -> dict[str, float]:
    pixels = np.asarray(image.convert("RGB"), dtype=np.uint8)
    peak = pixels.max(axis=2)  # one burned channel is already glare
    luma = np.asarray(image.convert("L"), dtype=np.float32)
    return {
        "burned_pct": round(float((peak >= 250).mean() * 100), 3),
        "near_burned_pct": round(float((peak >= 235).mean() * 100), 3),
        "mean_luma": round(float(luma.mean()), 1),
        "p99_luma": round(float(np.percentile(luma, 99)), 1),
        "contrast_std": round(float(luma.std()), 1),
    }


def fuse(paths: list[Path]) -> Image.Image:
    """Simple single-scale Mertens exposure fusion: each pixel weighs more in the photo where it
    is best exposed, so burned areas take their detail from the darker photo."""
    images = [np.asarray(Image.open(path).convert("RGB"), dtype=np.float32) / 255 for path in paths]
    weights = [np.exp(-((image.mean(axis=2) - 0.5) ** 2) / (2 * 0.2**2)) + 1e-6 for image in images]
    total = sum(weights)
    fused = sum(image * (weight / total)[..., None] for image, weight in zip(images, weights, strict=True))
    return Image.fromarray((np.clip(fused, 0, 1) * 255).astype(np.uint8))


def contact_sheet(rows: list[dict[str, Any]], output: Path, thumb_width: int = 360, columns: int = 4) -> None:
    font = ImageFont.truetype(str(FONT_PATH), 15) if FONT_PATH.exists() else ImageFont.load_default()
    thumbs = []
    for row in rows:
        image = Image.open(row["file"]).convert("RGB")
        image.thumbnail((thumb_width, thumb_width * 2))
        thumbs.append((row, image))
    cell_height = max(image.height for _, image in thumbs) + 48
    sheet_rows = (len(thumbs) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * (thumb_width + 10) + 10, sheet_rows * cell_height + 10), "white")
    draw = ImageDraw.Draw(sheet)
    for index, (row, image) in enumerate(thumbs):
        x = 10 + (index % columns) * (thumb_width + 10)
        y = 10 + (index // columns) * cell_height
        sheet.paste(image, (x, y))
        draw.text((x, y + image.height + 4), f"{row['n']:02d} {row['name']}", fill="black", font=font)
        summary = f"burned {row['burned_pct']}% · near {row['near_burned_pct']}% · mean {row['mean_luma']}"
        color = "#b00020" if row["burned_pct"] >= 1 else "#333333"
        draw.text((x, y + image.height + 22), summary, fill=color, font=font)
    sheet.save(output, quality=88)


def write_results(rows: list[dict[str, Any]], output: Path) -> None:
    with output.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[key for key in rows[0] if key != "file"] + ["file"])
        writer.writeheader()
        writer.writerows({**row, "file": Path(row["file"]).name} for row in rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="*", help="only these settings")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    setup_logging()
    if args.list:
        for setting in SETTINGS:
            extra = " ".join(setting.camera_args)
            print(f"{setting.name:24s} light={setting.light} warmup={setting.warmup_seconds}s {extra}")
        return 0
    if subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", "raiz-capture.service"]).returncode == 0:
        sys.exit("raiz-capture is taking a photo right now; wait for it to finish")

    config = CaptureConfig.load()
    corners = rectify.parse_corners(config.rectify_corners) if config.rectify_corners else None
    chosen = [setting for setting in SETTINGS if not args.only or setting.name in args.only]
    output = BASE_DIR / "tests" / f"glare_{datetime.now():%Y%m%d_%H%M%S}"
    (output / "raw").mkdir(parents=True)

    relay = Relay(config.relay_pin, config.relay_active_low)
    rows: list[dict[str, Any]] = []
    try:
        for number, setting in enumerate(chosen, 1):
            raw = output / "raw" / f"{number:02d}_{setting.name}.jpg"
            relay.set(setting.light)
            time.sleep(setting.warmup_seconds)
            started = time.monotonic()
            try:
                capture(raw, config, setting.camera_args)
            finally:
                relay.set(False)
            with Image.open(raw) as image:
                result = rectify.process(image, corners, config.rectify_rotate) if corners else image.copy()
            final = output / f"{number:02d}_{setting.name}.jpg"
            result.save(final, quality=rectify.JPEG_QUALITY)
            row = {
                "n": number,
                "name": setting.name,
                "light": setting.light,
                "warmup_s": setting.warmup_seconds,
                "args": " ".join(setting.camera_args),
                "capture_s": round(time.monotonic() - started, 1),
                **metrics(result),
                "file": final,
            }
            rows.append(row)
            print(
                f"{number:02d} {setting.name:24s} burned {row['burned_pct']:6.2f}%  "
                f"near {row['near_burned_pct']:6.2f}%  mean {row['mean_luma']:5.1f}",
                flush=True,
            )
            time.sleep(1)  # let the relay rest between photos
    finally:
        relay.close()

    by_name = {row["name"]: row["file"] for row in rows}
    if all(source in by_name for source in FUSION_SOURCES):
        fused = fuse([by_name[source] for source in FUSION_SOURCES])
        final = output / f"{len(rows) + 1:02d}_{FUSION_NAME}.jpg"
        fused.save(final, quality=rectify.JPEG_QUALITY)
        rows.append(
            {
                "n": len(rows) + 1,
                "name": FUSION_NAME,
                "light": True,
                "warmup_s": "",
                "args": "+".join(FUSION_SOURCES),
                "capture_s": "",
                **metrics(fused),
                "file": final,
            }
        )

    write_results(rows, output / "results.csv")
    contact_sheet(rows, output / "contact_sheet.jpg")
    print(f"done: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
