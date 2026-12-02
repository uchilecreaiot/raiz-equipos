#!/usr/bin/env python3
"""raiz-lab-03: envía la cola de client/biogrow_pending/ a BIOGROW IoT (POST /api/scans).

tomar_foto.sh deja ahí una copia de la foto de cada ciclo (con su hora ya corregida por NTP) antes
de que enviar_api.py se la lleve a la API de telemetría; así la misma foto llega a las dos
plataformas. Se llama una sola vez por ciclo, antes de apagar: sin red, la copia queda para el
siguiente encendido (no hay timer, la ESP32 enciende la Pi cada ~3 h). 400/413/422: se aparta a
rechazados_biogrow/ con .motivo.txt. 401/403: se detiene sin tocar nada (clave mala o revocada).

Configuración en client/biogrow.env (0600): BIOGROW_URL y BIOGROW_TOKEN. Sin ese archivo, BIOGROW
queda desactivado y el script no hace nada.

  ./biogrow_send.py           envía lo pendiente
  ./biogrow_send.py --status  muestra pendientes y rechazados
"""
import argparse
import json
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
QUEUE = BASE_DIR / "biogrow_pending"
REJECTED = BASE_DIR / "rechazados_biogrow"
USER_AGENT = "raiz-lab-03/1.0 (biogrow-send)"
RETRIES = 3


def read_env(path):
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def reject(photo, meta, reason):
    REJECTED.mkdir(parents=True, exist_ok=True)
    photo.rename(REJECTED / photo.name)
    if meta.exists():
        meta.rename(REJECTED / meta.name)
    (REJECTED / (photo.stem + ".motivo.txt")).write_text(reason + "\n")
    print(f"[RECHAZADA] {photo.name}: {reason}", file=sys.stderr)


def send(session, url, token, photo, meta):
    """Devuelve 'ok', 'retry', 'stop' o 'rejected'."""
    data = {"trigger": "schedule"}
    if meta.exists():
        data["captured_at"] = json.loads(meta.read_text()).get("captured_at")
    for attempt in range(RETRIES):
        try:
            with photo.open("rb") as f:
                r = session.post(f"{url}/api/scans", data=data,
                                 files={"file": (photo.name, f, "image/jpeg")},
                                 headers={"Authorization": f"Bearer {token}"}, timeout=60)
        except requests.RequestException as exc:
            print(f"[AVISO] {photo.name}: sin conexión ({exc.__class__.__name__})", file=sys.stderr)
            wait = 2 ** attempt * 5
        else:
            if r.ok:
                return "ok"
            if r.status_code in (401, 403):
                print(f"[ERROR] BIOGROW respondió {r.status_code}: revisa BIOGROW_TOKEN", file=sys.stderr)
                return "stop"
            if r.status_code in (400, 413, 415, 422):
                reject(photo, meta, f"HTTP {r.status_code}: {r.text[:500]}")
                return "rejected"
            print(f"[AVISO] {photo.name}: HTTP {r.status_code}", file=sys.stderr)
            wait = float(r.headers.get("Retry-After", 2 ** attempt * 5) or 5)
        if attempt < RETRIES - 1:
            time.sleep(min(wait, 60))
    return "retry"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    QUEUE.mkdir(parents=True, exist_ok=True)
    pending = sorted(QUEUE.glob("*.jpg"))
    if a.status:
        rejected = sorted(REJECTED.glob("*.jpg")) if REJECTED.exists() else []
        print(f"pendientes: {len(pending)}  rechazadas: {len(rejected)}")
        for p in pending:
            print("  pendiente", p.name)
        for p in rejected:
            print("  rechazada", p.name)
        return 0

    env_path = BASE_DIR / "biogrow.env"
    if not env_path.exists():
        return 0  # BIOGROW desactivado en este equipo
    env = read_env(env_path)
    url, token = env["BIOGROW_URL"].rstrip("/"), env["BIOGROW_TOKEN"]
    sent = 0
    with requests.Session() as s:
        s.headers["User-Agent"] = USER_AGENT
        for photo in pending:
            meta = photo.with_suffix(".json")
            result = send(s, url, token, photo, meta)
            if result == "ok":
                photo.unlink()
                meta.unlink(missing_ok=True)
                sent += 1
            elif result in ("retry", "stop"):
                break
    left = len(list(QUEUE.glob("*.jpg")))
    print(f"[BIOGROW] enviadas {sent}, pendientes {left}")
    return 0 if left == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
