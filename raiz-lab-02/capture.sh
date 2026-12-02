#!/bin/bash
# raiz-lab-02: toma la foto del rizotrón con la luz encendida, la endereza al marco y la deja en la
# cola de raiz-agente, que la envía a la API de telemetría (equipo enlazado el 2026-11-25).
# Si existe biogrow.env, la misma foto va también a BIOGROW IoT (biogrow_send.py, desde 2026-11-26).
# La ejecuta raiz-capture.timer a las 00, 03, … 21 h. Se configura en config.env (en esta misma carpeta).
#
#   ./capture.sh               captura, endereza y encola para la API
#   ./capture.sh --no-upload   captura y endereza, pero no encola (la foto queda en photos/)
#   ./capture.sh --test-relay  enciende la luz 5 s y la apaga

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -f "$SCRIPT_DIR/config.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$SCRIPT_DIR/config.env"
    set +a
fi
export RAIZ_CAMERA_DIR="$SCRIPT_DIR"

exec python3 - "$@" <<'PY'
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(os.environ["RAIZ_CAMERA_DIR"])

RELAY_PIN = int(os.getenv("RELAY_PIN", "26"))
RELAY_ACTIVE_LOW = os.getenv("RELAY_ACTIVE_LOW", "0").strip().lower() in {"1", "true", "yes", "on"}
NODE_ID = os.getenv("NODE_ID", socket.gethostname())
PHOTOS_DIR = Path(os.getenv("PHOTOS_DIR", str(BASE_DIR / "photos")))
CAM_WIDTH = int(os.getenv("CAM_WIDTH", "2592"))
CAM_HEIGHT = int(os.getenv("CAM_HEIGHT", "1944"))
CAM_QUALITY = int(os.getenv("CAM_QUALITY", "90"))
# Encuadre: los cuatro vértices del marco en fracción de la foto, desde arriba a la izquierda y
# en sentido horario ("x,y x,y x,y x,y"), y el giro en sentido horario que se aplica después de
# enderezar (0/90/180/270). Sin vértices, la foto queda tal como sale de la cámara. Ver rectify.py.
RECTIFY_CORNERS = os.getenv("RECTIFY_CORNERS", "").strip()
RECTIFY_ROTATE = int(os.getenv("RECTIFY_ROTATE", "0") or 0)
# Elegidos el 2026-11-26 con glare_test.py: bajan el quemado por el reflejo de las LED sin oscurecer
# el resto (config "low_contrast_ev_minus1" de esa prueba).
CAM_CONTRAST = os.getenv("CAM_CONTRAST", "0.8")
CAM_EV = os.getenv("CAM_EV", "-1")

LIGHT_WARMUP_SEC = 2
CAMERA_TIMEOUT_SEC = 30
QUEUE_TIMEOUT_SEC = 30
BIOGROW_QUEUE = BASE_DIR / "outbox" / "biogrow"
BIOGROW_TIMEOUT_SEC = 240


class Relay:
    """Relé de la luz, conectado al GPIO BCM 26 (pin físico 37)."""

    def __init__(self, pin: int):
        self.pin = pin
        self.active_high = not RELAY_ACTIVE_LOW
        self.device = None
        self.backend = ""
        try:
            from gpiozero import OutputDevice

            # Se usa la misma instancia mientras dura toda la foto.
            self.device = OutputDevice(pin, active_high=self.active_high, initial_value=False)
            self.backend = "gpiozero"
        except Exception as exc:
            if shutil.which("pinctrl") is None:
                raise RuntimeError(f"No se pudo iniciar gpiozero ({exc}) y pinctrl no existe") from exc
            self.backend = "pinctrl"
            self._set_with_pinctrl(False)

    def _set_with_pinctrl(self, enabled: bool) -> None:
        # Convierte el estado lógico al nivel físico que espera la placa instalada.
        level = "dh" if enabled == self.active_high else "dl"
        subprocess.run(["pinctrl", "set", str(self.pin), "op", level], check=True)

    def set(self, enabled: bool) -> None:
        if self.device is not None:
            self.device.on() if enabled else self.device.off()
        else:
            self._set_with_pinctrl(enabled)
        state = "ENCENDIDO" if enabled else "APAGADO"
        polarity = "activo-LOW" if RELAY_ACTIVE_LOW else "activo-HIGH"
        print(f"[RELE] GPIO BCM {self.pin}: {state} ({self.backend}, {polarity})", flush=True)

    def close(self) -> None:
        # Solo se apaga: no se llama a gpiozero .close() ni se vuelve a fijar el pin con
        # pinctrl. Esa transición extra (apagar y luego liberar o volver a fijar) dispara algunos
        # módulos de relé, que se comportan como un interruptor con memoria, y deja la luz
        # encendida aunque el estado lógico final sea "apagado".
        self.set(False)


def take_photo(relay: Relay) -> tuple[Path, datetime]:
    """Enciende la luz, toma la foto, apaga la luz y devuelve la ruta y la hora (con zona) de la foto."""
    camera = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    if camera is None:
        raise RuntimeError("No se encontró rpicam-still ni libcamera-still")

    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    taken_at = datetime.now().astimezone().replace(microsecond=0)
    stamp = taken_at.strftime("%Y-%m-%d_%H-%M-%S")
    target = PHOTOS_DIR / f"pending_{NODE_ID}_{stamp}.jpg"

    relay.set(True)
    try:
        time.sleep(LIGHT_WARMUP_SEC)
        subprocess.run(
            [
                camera,
                "--output", str(target),
                "--width", str(CAM_WIDTH),
                "--height", str(CAM_HEIGHT),
                "--quality", str(CAM_QUALITY),
                "--contrast", CAM_CONTRAST,
                "--ev", CAM_EV,
                "--nopreview",
                "--timeout", "2500",
            ],
            check=True,
            timeout=CAMERA_TIMEOUT_SEC,
        )
    finally:
        relay.set(False)

    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("La cámara no generó una foto válida")
    return target, taken_at


def rectify_in_place(path: Path) -> None:
    """Reemplaza la foto por su versión enderezada, recortada y girada. Si algo falla, deja la
    original tal cual: es mejor tener una foto sin enderezar que no tener ninguna."""
    if not RECTIFY_CORNERS:
        return
    tmp = path.with_name(path.stem + ".tmp.jpg")
    try:
        sys.path.insert(0, str(BASE_DIR))
        sys.dont_write_bytecode = True  # no deja __pycache__ en la carpeta
        import rectify
        from PIL import Image

        corners = rectify.parse_corners(RECTIFY_CORNERS)
        with Image.open(path) as image:
            result = rectify.process(image, corners, RECTIFY_ROTATE)
        result.save(tmp, quality=rectify.JPEG_QUALITY)
        os.replace(tmp, path)
        print(f"[OK] Foto enderezada y girada {RECTIFY_ROTATE}°: {result.width}x{result.height}", flush=True)
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        print(f"[AVISO] No se pudo enderezar; se conserva la original: {exc}", file=sys.stderr)


def queue_biogrow(path: Path, taken_at: datetime) -> None:
    """Deja una copia en outbox/biogrow/ (la envía biogrow_send.py) antes de que raiz-agente
    se lleve la original. Sin biogrow.env, BIOGROW está desactivado."""
    if not (BASE_DIR / "biogrow.env").exists():
        return
    try:
        BIOGROW_QUEUE.mkdir(parents=True, exist_ok=True)
        tmp = BIOGROW_QUEUE / f".{path.name}.tmp"
        shutil.copy2(path, tmp)
        (BIOGROW_QUEUE / f"{path.stem}.json").write_text(json.dumps({"captured_at": taken_at.isoformat()}))
        tmp.rename(BIOGROW_QUEUE / path.name)
    except Exception as exc:
        print(f"[AVISO] No se pudo encolar para BIOGROW: {exc}", file=sys.stderr)


def send_biogrow() -> None:
    if not any(BIOGROW_QUEUE.glob("*.jpg")):
        return
    try:
        subprocess.run([sys.executable, str(BASE_DIR / "biogrow_send.py")], timeout=BIOGROW_TIMEOUT_SEC)
    except Exception as exc:
        print(f"[AVISO] BIOGROW: {exc}; reintenta biogrow-send.timer", file=sys.stderr)


def upload(path: Path, taken_at: datetime) -> bool:
    """Entrega la foto a raiz-agente, que la envía a la API de telemetría (telemetria.rouze.cl) y
    reintenta solo si no hay red. Si la entrega falla, la foto queda en photos/."""
    if shutil.which("raiz-agente") is None:
        print("[AVISO] raiz-agente no está instalado (enlaza el equipo); la foto queda pendiente.")
        return False
    try:
        subprocess.run(["raiz-agente", "foto", str(path), "--fecha", taken_at.isoformat(), "--mover"],
                       check=True, timeout=QUEUE_TIMEOUT_SEC)
    except Exception as exc:
        print(f"[AVISO] No se pudo encolar; se conserva la foto: {exc}", file=sys.stderr)
        return False
    print("[OK] Foto en la cola de raiz-agente (se envía sola; ver: raiz-agente estado).")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-relay", action="store_true", help="enciende la luz 5 s y la apaga")
    parser.add_argument("--no-upload", action="store_true", help="toma la foto pero no la sube")
    args = parser.parse_args()

    relay = Relay(RELAY_PIN)
    try:
        relay.set(False)
        if args.test_relay:
            relay.set(True)
            time.sleep(5)
            relay.set(False)
            return 0

        photo, taken_at = take_photo(relay)
        rectify_in_place(photo)
        print(f"[OK] Foto: {photo} ({photo.stat().st_size} bytes)", flush=True)
        if not args.no_upload:
            queue_biogrow(photo, taken_at)
            upload(photo, taken_at)
            send_biogrow()
        return 0
    finally:
        relay.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1)
PY
