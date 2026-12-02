#!/usr/bin/env python3
"""raiz-lab-02: compara configuraciones de luz y cámara para reducir el reflejo en el vidrio del rizotrón.

Toma una foto por configuración, la endereza igual que capture.sh (vértices y giro de config.env) y mide
el reflejo dentro del marco: % de píxeles quemados (>=250) y casi quemados (>=235). Arma además una
fusión de exposiciones (base + ev_minus2) y una hoja de contactos para comparar a ojo.
No envía nada a la API: todo queda en tests/glare_<fecha>/ (results.csv, contact_sheet.jpg, fotos).

  ./glare_test.py                 serie completa (~1,5 min)
  ./glare_test.py --only base light_off
  ./glare_test.py --list
"""
import argparse
import csv
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
sys.dont_write_bytecode = True
import rectify  # noqa: E402

# nombre, luz encendida, segundos de calentamiento de la luz, argumentos extra de rpicam-still
CONFIGS = [
    ("base", True, 2, []),  # lo que usa capture.sh hoy
    ("ev_minus1", True, 2, ["--ev", "-1"]),
    ("ev_minus2", True, 2, ["--ev", "-2"]),
    ("metering_average", True, 2, ["--metering", "average"]),
    ("metering_spot", True, 2, ["--metering", "spot"]),
    ("manual_8ms_gain1", True, 2, ["--shutter", "8000", "--gain", "1"]),
    ("manual_16ms_gain1", True, 2, ["--shutter", "16000", "--gain", "1"]),
    ("low_contrast_ev_minus1", True, 2, ["--contrast", "0.8", "--ev", "-1"]),
    ("warmup_10s", True, 10, []),
    ("light_off", False, 0, []),
    ("light_off_ev_plus1", False, 0, ["--ev", "1"]),
]
FUSION = ("fusion_base_ev_minus2", "base", "ev_minus2")


def read_env(path):
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Light:
    """Mismo manejo del relé que capture.sh: una sola instancia y al final solo se apaga."""

    def __init__(self, pin, active_low):
        from gpiozero import OutputDevice
        self.dev = OutputDevice(pin, active_high=not active_low, initial_value=False)

    def set(self, on):
        self.dev.on() if on else self.dev.off()


def capture(path, width, height, quality, extra):
    cam = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    subprocess.run([cam, "--output", str(path), "--width", str(width), "--height", str(height),
                    "--quality", str(quality), "--nopreview", "--timeout", "2500", *extra],
                   check=True, timeout=40, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def metrics(img):
    a = np.asarray(img.convert("RGB"), dtype=np.uint8)
    peak = a.max(axis=2)  # un canal quemado ya es reflejo
    luma = np.asarray(img.convert("L"), dtype=np.float32)
    return {"burned_pct": round(float((peak >= 250).mean() * 100), 3),
            "near_burned_pct": round(float((peak >= 235).mean() * 100), 3),
            "mean_luma": round(float(luma.mean()), 1),
            "p99_luma": round(float(np.percentile(luma, 99)), 1),
            "contrast_std": round(float(luma.std()), 1)}


def fuse(paths):
    """Fusión de exposiciones simple (Mertens de una escala): cada píxel pesa más en la foto donde
    está mejor expuesto, así las zonas quemadas toman el detalle de la foto más oscura."""
    imgs = [np.asarray(Image.open(p).convert("RGB"), dtype=np.float32) / 255 for p in paths]
    w = [np.exp(-((i.mean(axis=2) - 0.5) ** 2) / (2 * 0.2 ** 2)) + 1e-6 for i in imgs]
    total = sum(w)
    out = sum(i * (wi / total)[..., None] for i, wi in zip(imgs, w))
    return Image.fromarray((np.clip(out, 0, 1) * 255).astype(np.uint8))


def contact_sheet(rows, out, thumb_w=360):
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    font = ImageFont.truetype(font_path, 15) if Path(font_path).exists() else ImageFont.load_default()
    thumbs = []
    for r in rows:
        im = Image.open(r["file"]).convert("RGB")
        im.thumbnail((thumb_w, thumb_w * 2))
        thumbs.append((r, im))
    cols = 4
    th = max(im.height for _, im in thumbs)
    cell_h = th + 48
    sheet = Image.new("RGB", (cols * (thumb_w + 10) + 10, ((len(thumbs) + cols - 1) // cols) * cell_h + 10), "white")
    d = ImageDraw.Draw(sheet)
    for n, (r, im) in enumerate(thumbs):
        x, y = 10 + (n % cols) * (thumb_w + 10), 10 + (n // cols) * cell_h
        sheet.paste(im, (x, y))
        d.text((x, y + im.height + 4), f"{r['n']:02d} {r['name']}", fill="black", font=font)
        d.text((x, y + im.height + 22), f"quemado {r['burned_pct']}% · casi {r['near_burned_pct']}% · media {r['mean_luma']}",
               fill="#b00020" if r["burned_pct"] >= 1 else "#333333", font=font)
    sheet.save(out, quality=88)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="solo estas configuraciones")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        for name, light, warm, extra in CONFIGS:
            print(f"{name:24s} luz={'sí' if light else 'no'} calentamiento={warm}s {' '.join(extra)}")
        return 0
    if subprocess.run(["systemctl", "is-active", "--quiet", "raiz-capture.service"]).returncode == 0:
        sys.exit("raiz-capture está tomando una foto ahora; espera que termine")

    env = read_env(BASE_DIR / "config.env")
    width, height = int(env.get("CAM_WIDTH", 2592)), int(env.get("CAM_HEIGHT", 1944))
    quality = int(env.get("CAM_QUALITY", 90))
    corners = rectify.parse_corners(env["RECTIFY_CORNERS"]) if env.get("RECTIFY_CORNERS") else None
    rotate = int(env.get("RECTIFY_ROTATE", 0) or 0)
    configs = [c for c in CONFIGS if not a.only or c[0] in a.only]

    out = BASE_DIR / "tests" / f"glare_{datetime.now():%Y%m%d_%H%M%S}"
    (out / "raw").mkdir(parents=True)
    light = Light(int(env.get("RELAY_PIN", 26)), env.get("RELAY_ACTIVE_LOW", "0").lower() in {"1", "true", "yes", "on"})
    rows = []
    try:
        for n, (name, on, warm, extra) in enumerate(configs, 1):
            raw = out / "raw" / f"{n:02d}_{name}.jpg"
            light.set(on)
            time.sleep(warm)
            t0 = time.monotonic()
            try:
                capture(raw, width, height, quality, extra)
            finally:
                light.set(False)
            with Image.open(raw) as im:
                img = rectify.process(im, corners, rotate) if corners else im.copy()
            final = out / f"{n:02d}_{name}.jpg"
            img.save(final, quality=rectify.JPEG_QUALITY)
            r = {"n": n, "name": name, "light": on, "warmup_s": warm, "args": " ".join(extra),
                 "capture_s": round(time.monotonic() - t0, 1), **metrics(img), "file": final}
            rows.append(r)
            print(f"{n:02d} {name:24s} quemado {r['burned_pct']:6.2f}%  casi {r['near_burned_pct']:6.2f}%  "
                  f"media {r['mean_luma']:5.1f}", flush=True)
            time.sleep(1)  # deja descansar el relé entre fotos
    finally:
        light.set(False)

    have = {r["name"]: r["file"] for r in rows}
    fname, *srcs = FUSION
    if all(s in have for s in srcs):
        img = fuse([have[s] for s in srcs])
        final = out / f"{len(rows) + 1:02d}_{fname}.jpg"
        img.save(final, quality=rectify.JPEG_QUALITY)
        rows.append({"n": len(rows) + 1, "name": fname, "light": True, "warmup_s": "", "args": "+".join(srcs),
                     "capture_s": "", **metrics(img), "file": final})
        print(f"{rows[-1]['n']:02d} {fname:24s} quemado {rows[-1]['burned_pct']:6.2f}%  casi {rows[-1]['near_burned_pct']:6.2f}%")

    with open(out / "results.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[k for k in rows[0] if k != "file"] + ["file"])
        w.writeheader()
        w.writerows({**r, "file": Path(r["file"]).name} for r in rows)
    contact_sheet(rows, out / "contact_sheet.jpg")
    print(f"listo: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
