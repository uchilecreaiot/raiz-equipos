#!/usr/bin/env python3
"""raiz-lab-02: envía las fotos de outbox/biogrow/ a BIOGROW IoT (POST /api/scans).

capture.sh deja ahí una copia de cada foto (AAAAMMDDTHHMMSSZ.jpg + .json con la hora de captura)
antes de entregarla a raiz-agente, así la misma foto llega a las dos plataformas.
Borra la copia solo tras un 2xx. Sin red, 429 o 5xx: queda para el próximo intento
(biogrow-send.timer, cada 15 min). 400/413/422: se aparta a outbox/biogrow_rejected/ con .reason.txt.
401/403: se detiene sin tocar nada (clave mala o revocada).

Configuración en biogrow.env (misma carpeta, 0600): BIOGROW_URL y BIOGROW_TOKEN.

  ./biogrow_send.py           envía lo pendiente
  ./biogrow_send.py --status  muestra pendientes y rechazados
"""
import argparse
import fcntl
import json
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
QUEUE = BASE_DIR / "outbox" / "biogrow"
REJECTED = BASE_DIR / "outbox" / "biogrow_rejected"
USER_AGENT = "raiz-lab-02/1.0 (biogrow-send)"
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
    (REJECTED / (photo.stem + ".reason.txt")).write_text(reason + "\n")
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

    lock = open(QUEUE / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # otro envío ya está corriendo

    env = read_env(BASE_DIR / "biogrow.env")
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
