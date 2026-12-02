#!/usr/bin/env python3
"""raiz-lab-02: lee 2 DS18B20 (GPIO4, pin 7) y 1 DHT22 (GPIO17, pin 11) y envía la lectura.

Lo ejecuta raiz-sensores.timer cada 15 min. Usa los drivers del kernel (activados el 2026-12-01 en
/boot/firmware/config.txt con dtoverlay=w1-gpio,gpiopin=4 y dtoverlay=dht11,gpiopin=17), así que no
necesita librerías de Python para leer los sensores.

Destinos:
  - Rouze (telemetria.rouze.cl): siempre, vía `raiz-agente medir` (cola propia con reintentos).
  - BIOGROW IoT por MQTT: solo si existe biogrow-mqtt.env (misma carpeta, 0600) con
    MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASSWORD y MQTT_TOPIC
    (biogrow/{tenant}/{sitio}/{dispositivo}). Publica un JSON plano en MQTT_TOPIC/telemetry, igual
    que el firmware de ejemplo de BioGrow. BioGrow no recibe la hora de la medida (la pone al
    llegar), así que no se encola: si no hay conexión, esa lectura no llega a BioGrow.

Qué sonda es cuál se fija en sensores.env: SONDA_10CM y SONDA_20CM con el ID 28-xxxxxxxxxxxx.

  ./medir.py            mide y envía
  ./medir.py --solo-leer  mide y muestra, sin enviar (también lista las sondas encontradas)
"""
import argparse
import json
import socket
import ssl
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
W1_DIR = Path("/sys/bus/w1/devices")
IIO_DIR = Path("/sys/bus/iio/devices")

# Canales que van a BioGrow, con el mismo nombre que en Rouze (decidido el 2026-12-01). BioGrow los
# autodescubre por nombre y quedan fijos tras la primera lectura.
BIOGROW_CAMPOS = ("soil_temperature@10", "soil_temperature@20", "enclosure_temperature", "enclosure_humidity")


def read_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def leer_ds18b20(rom: str):
    """°C de una sonda, o None. Revisa el CRC y descarta 85 °C (valor de encendido) y -127."""
    path = W1_DIR / rom / "w1_slave"
    for _ in range(3):
        try:
            lines = path.read_text().splitlines()
        except OSError:
            time.sleep(1)
            continue
        if len(lines) == 2 and lines[0].strip().endswith("YES") and "t=" in lines[1]:
            t = int(lines[1].split("t=")[1]) / 1000
            if t not in (85.0, -127.0):
                return round(t, 2)
        time.sleep(1)
    return None


def leer_dht22():
    """(°C, %HR) del DHT22 por el driver IIO del kernel, o (None, None). El DHT falla seguido
    (EIO/timeout): se reintenta, respetando los 2 s mínimos entre lecturas."""
    dev = next((d for d in IIO_DIR.glob("iio:device*")
                if (d / "name").exists() and (d / "name").read_text().strip().startswith("dht11")), None)
    if dev is None:
        return None, None
    for _ in range(6):
        try:
            t = int((dev / "in_temp_input").read_text()) / 1000
            h = int((dev / "in_humidityrelative_input").read_text()) / 1000
            if -40 <= t <= 80 and 0 <= h <= 100:
                return round(t, 1), round(h, 1)
        except OSError:
            pass
        time.sleep(2.5)
    return None, None


def medir(cfg: dict) -> dict:
    medidas = {}
    for canal, clave in (("soil_temperature@10", "SONDA_10CM"), ("soil_temperature@20", "SONDA_20CM")):
        rom = cfg.get(clave)
        if rom:
            v = leer_ds18b20(rom)
            if v is None:
                print(f"[AVISO] {canal}: sin lectura de {rom}", file=sys.stderr)
            else:
                medidas[canal] = v
    t, h = leer_dht22()
    if t is None:
        print("[AVISO] DHT22: sin lectura", file=sys.stderr)
    else:
        medidas["enclosure_temperature"] = t
        medidas["enclosure_humidity"] = h
    return medidas


def enviar_rouze(medidas: dict, fecha: str) -> bool:
    args = ["raiz-agente", "medir", "--fecha", fecha] + [f"{k}={v}" for k, v in medidas.items()]
    try:
        subprocess.run(args, check=True, timeout=60)
        print("[ROUZE] en cola de raiz-agente")
        return True
    except Exception as exc:
        print(f"[AVISO] ROUZE: no se pudo encolar: {exc}", file=sys.stderr)
        return False


def enviar_biogrow(medidas: dict) -> bool:
    env = read_env(BASE_DIR / "biogrow-mqtt.env")
    if not env.get("MQTT_HOST"):
        return True  # BioGrow MQTT no configurado
    import paho.mqtt.client as mqtt

    payload = json.dumps({k: v for k, v in medidas.items() if k in BIOGROW_CAMPOS},
                         separators=(",", ":"))
    topic = env["MQTT_TOPIC"].rstrip("/")
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=env.get("MQTT_CLIENT_ID", f"pi-{socket.gethostname()}"))
    client.username_pw_set(env["MQTT_USER"], env["MQTT_PASSWORD"])
    client.tls_set(cert_reqs=ssl.CERT_REQUIRED)  # valida el certificado con las CA del sistema
    client.will_set(f"{topic}/status", '{"online":false}', qos=1, retain=True)
    try:
        client.connect(env["MQTT_HOST"], int(env.get("MQTT_PORT", "8883")), keepalive=30)
        client.loop_start()
        client.publish(f"{topic}/status", '{"online":true}', qos=1, retain=True)
        info = client.publish(f"{topic}/telemetry", payload, qos=1)
        info.wait_for_publish(timeout=20)
        ok = info.is_published()
        # Desconexión limpia: el LWT no se dispara y el estado queda "online" hasta la próxima.
        client.disconnect()
        client.loop_stop()
    except Exception as exc:
        print(f"[AVISO] BIOGROW: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return False
    print(f"[BIOGROW] {'publicado' if ok else 'FALLO'}: {payload}")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--solo-leer", action="store_true")
    a = ap.parse_args()

    cfg = read_env(BASE_DIR / "sensores.env")
    if a.solo_leer:
        for d in sorted(W1_DIR.glob("28-*")):
            print(f"sonda {d.name}: {leer_ds18b20(d.name)} °C")

    fecha = datetime.now().astimezone().replace(microsecond=0).isoformat()
    medidas = medir(cfg)
    print(f"[{fecha}] {json.dumps(medidas)}")
    if a.solo_leer or not medidas:
        return 0 if medidas else 1
    ok = enviar_rouze(medidas, fecha)
    ok = enviar_biogrow(medidas) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
