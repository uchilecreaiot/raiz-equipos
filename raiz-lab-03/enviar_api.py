#!/usr/bin/env python3
"""Envía la cola de un equipo Raíz 4.0 a la API de telemetría (HTTPS, telemetria.rouze.cl).

Orden: primero los JSON de sensores (pesan bytes), después las fotos (~1 MB cada una).
Cada JSON trae la lectura actual de la ESP32 y su `historial` (las lecturas tomadas desde el ciclo
anterior); se envían todas, cada una con su hora (ver lecturas_de).
- 2xx: el archivo sale de la cola.
- Red caída, 429 o 5xx: hasta 3 intentos con espera exponencial; si sigue fallando se detiene
  y todo queda en la cola para el próximo ciclo (no gasta datos insistiendo).
- 422 en un JSON: reenvía medida por medida y conserva las válidas; las inválidas se anotan.
- 409/413/422 definitivos: el archivo se aparta a rechazados_api/ con el motivo y se sigue.
- 401/403: la clave no sirve; se detiene sin tocar la cola.
Nunca imprime la clave. Sale con 0 si la cola quedó vacía y 1 si queda algo.

Uso: enviar_api.py [--cola DIR] [--clave-archivo ARCHIVO] [--url URL] [--zona TZ]
"""
import argparse
import json
import math
import random
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

USER_AGENT = "raiz-lab-03/1.1"
# Campo del JSON de la ESP32 -> canal del sensor en la base
CANALES = {
    "temp_suelo_1": {"variable": "soil_temperature", "profundidad_cm": 10},
    "temp_suelo_2": {"variable": "soil_temperature", "profundidad_cm": 20},
    "temp_caja": {"variable": "enclosure_temperature"},
    "hum_caja": {"variable": "enclosure_humidity"},
}
ERRORES_DS18B20 = {-127.0, 85.0}  # lo que entrega la sonda de suelo cuando la lectura falla
SIN_DATO = -99.9  # firmware ESP32 anterior a 2026-11-11: sensor sin lectura (el actual manda null)
FECHA_NOMBRE = re.compile(r"_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})\.(?:json|jpe?g|png)$", re.I)
INTENTOS = 3
TIMEOUT = (10, 60)  # conexión, respuesta (s)


class SinConexion(Exception):
    pass


class ClaveRechazada(Exception):
    pass


def log(msg):
    print(f"[API] {msg}", flush=True)


def fecha_nombre(p, zona):
    m = FECHA_NOMBRE.search(p.name)
    return datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S").replace(tzinfo=zona).isoformat() if m else None


def medidas_de(datos, calidad):
    medidas, omitidas = [], []
    for campo, canal in CANALES.items():
        v = datos.get(campo)
        if (not es_numero(v) or float(v) == SIN_DATO
                or (canal["variable"] == "soil_temperature" and float(v) in ERRORES_DS18B20)):
            if campo in datos:
                omitidas.append(campo)
            continue
        medidas.append({**canal, "valor": float(v), **({"calidad": calidad} if calidad else {})})
    return medidas, omitidas


class Cliente:
    def __init__(self, url, clave):
        self.url = url
        self.s = requests.Session()  # reutiliza la conexión TLS entre envíos
        self.s.headers.update({"Authorization": f"Bearer {clave}", "User-Agent": USER_AGENT})

    def post(self, ruta, nombre, **kw):
        """Respuesta definitiva (2xx/4xx). Lanza SinConexion o ClaveRechazada."""
        for intento in range(1, INTENTOS + 1):
            t0 = time.monotonic()
            try:
                r = self.s.post(self.url + ruta, timeout=TIMEOUT, **kw)
                motivo = None if r.status_code != 429 and r.status_code < 500 else f"HTTP {r.status_code}"
            except requests.RequestException as e:
                r, motivo = None, type(e).__name__
            ms = int((time.monotonic() - t0) * 1000)
            if motivo is None:
                log(f"{nombre}: HTTP {r.status_code} en {ms} ms")
                if r.status_code in (401, 403):
                    raise ClaveRechazada(r.status_code)
                return r
            log(f"{nombre}: {motivo} en {ms} ms (intento {intento}/{INTENTOS})")
            if intento < INTENTOS:
                ra = r.headers.get("Retry-After", "") if r is not None else ""
                time.sleep(min(60.0, float(ra)) if ra.isdigit() else 2 ** intento + random.random())
        raise SinConexion(nombre)

    def ingesta(self, fecha, medidas, nombre):
        cuerpo = json.dumps({"fecha": fecha, "medidas": medidas}, separators=(",", ":"))
        return self.post("/v1/ingesta", nombre, data=cuerpo, headers={"Content-Type": "application/json"})


def detalle(r):
    try:
        return json.dumps(r.json(), ensure_ascii=False)[:300]
    except ValueError:
        return r.text[:300]


def apartar(p, motivo, copiar=False):
    destino = p.parent.parent / "rechazados_api"
    destino.mkdir(exist_ok=True)
    if copiar:
        (destino / p.name).write_bytes(p.read_bytes())
    else:
        p.replace(destino / p.name)
    with open(destino / (p.name + ".motivo.txt"), "a") as f:
        f.write(motivo + "\n")
    log(f"RECHAZADO {p.name}: {motivo}")


def es_numero(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def lecturas_de(datos, fecha, calidad, nombre):
    """La lectura actual y las del historial de la ESP32, cada una con su hora: [(fecha, lectura, calidad, etiqueta)].

    Hora de una lectura del historial = hora del ciclo - (min_uptime actual - min_uptime de la lectura).
    Si la ESP32 manda su min_uptime actual en la raíz del JSON, la hora es exacta. Si no (firmware de
    noviembre 2026), se deduce como la última del historial + el paso entre lecturas y va con
    calidad=2 (estimado). Con una sola lectura en el historial y sin min_uptime actual no hay cómo
    saber su hora: se omite.
    """
    salida = [(fecha, datos, calidad, "actual")]
    hist = [h for h in datos.get("historial") or [] if isinstance(h, dict) and es_numero(h.get("min_uptime"))]
    if not hist:
        return salida
    u_actual, cal_hist = datos.get("min_uptime"), calidad
    if not es_numero(u_actual):
        mins = sorted({h["min_uptime"] for h in hist})
        if len(mins) < 2:
            log(f"{nombre}: 1 lectura de historial sin min_uptime actual de la ESP32: no se puede fechar, se omite")
            return salida
        u_actual, cal_hist = mins[-1] + min(b - a for a, b in zip(mins, mins[1:])), max(calidad, 2)
    base = datetime.fromisoformat(fecha)
    for h in hist:
        atras = u_actual - h["min_uptime"]
        if not 0 < atras <= 72 * 60:
            log(f"{nombre}: lectura de historial min_uptime={h['min_uptime']} incoherente con {u_actual}, se omite")
            continue
        salida.append(((base - timedelta(minutes=atras)).isoformat(), h, cal_hist, f"hist-{atras:g}min"))
    return salida


def enviar_lectura(cli, fecha, lectura, calidad, etiqueta):
    """Envía una lectura (hasta 4 medidas). Devuelve (medidas guardadas, problemas)."""
    medidas, omitidas = medidas_de(lectura, calidad)
    if omitidas:
        log(f"{etiqueta}: omito valores no válidos de {', '.join(omitidas)}")
    if not medidas:
        return 0, []
    r = cli.ingesta(fecha, medidas, etiqueta)
    if 200 <= r.status_code < 300:
        return len(medidas), []
    if r.status_code != 422 or len(medidas) == 1:
        return 0, [f"{etiqueta}: HTTP {r.status_code} {detalle(r)}"]
    # Un valor fuera de rango rechaza toda la solicitud: rescata las medidas válidas una por una.
    ok, malas = 0, []
    for m in medidas:
        canal = m["variable"] + (f"@{m['profundidad_cm']:g}" if "profundidad_cm" in m else "")
        rm = cli.ingesta(fecha, [m], f"{etiqueta} {canal}")
        if 200 <= rm.status_code < 300:
            ok += 1
        else:
            malas.append(f"{etiqueta} {canal}={m['valor']}: HTTP {rm.status_code} {detalle(rm)}")
    return ok, malas


def enviar_json(cli, p, zona):
    """Envía un JSON de sensores (lectura actual + historial); al terminar está enviado o apartado."""
    try:
        datos = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        apartar(p, f"JSON ilegible: {e}")
        return
    # La fecha con zona que escribe tomar_foto.sh manda; si no está, la del nombre del archivo.
    fecha = datos.get("fecha") or fecha_nombre(p, zona)
    if not fecha:
        apartar(p, "sin fecha (ni campo 'fecha' ni AAAA-MM-DD_HH-MM-SS en el nombre)")
        return
    calidad = 1 if datos.get("hora_sincronizada") is False else 0  # 1 = dudoso
    if calidad:
        log(f"{p.name}: la hora no estaba sincronizada, se marca calidad=1 (dudoso)")
    lecturas = lecturas_de(datos, fecha, calidad, p.name)
    log(f"{p.name}: {len(lecturas)} lectura(s)")
    guardadas, problemas = 0, []
    for f, lectura, cal, etiqueta in lecturas:
        ok, pr = enviar_lectura(cli, f, lectura, cal, f"{p.name} {etiqueta}")
        guardadas += ok
        problemas += pr
    if not problemas and not guardadas:
        apartar(p, "sin medidas válidas")
    elif not problemas:
        p.unlink()
    elif guardadas:  # se guardó parte: queda copia del JSON con lo rechazado
        apartar(p, "rechazado en parte: " + "; ".join(problemas), copiar=True)
        p.unlink()
    else:
        apartar(p, "; ".join(problemas))


def enviar_foto(cli, p, zona):
    fecha = fecha_nombre(p, zona)
    if not fecha:
        apartar(p, "el nombre no trae fecha AAAA-MM-DD_HH-MM-SS")
        return
    contenido = p.read_bytes()
    tipo = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    log(f"{p.name}: {len(contenido) // 1024} KB")
    r = cli.post("/v1/fotos", p.name, data={"fecha": fecha}, files={"archivo": (p.name, contenido, tipo)})
    if 200 <= r.status_code < 300:
        p.unlink()
    else:
        apartar(p, f"HTTP {r.status_code} {detalle(r)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cola", default=str(Path.home() / "client" / "pending"))
    ap.add_argument("--clave-archivo", default=str(Path.home() / ".config" / "raiz" / "ingesta.key"))
    ap.add_argument("--url", default="https://telemetria.rouze.cl")
    ap.add_argument("--zona", default="America/Santiago")
    a = ap.parse_args()

    cola, zona = Path(a.cola), ZoneInfo(a.zona)
    archivos = sorted(p for p in cola.glob("*") if p.is_file()) if cola.is_dir() else []
    jsons = [p for p in archivos if p.suffix.lower() == ".json"]
    fotos = [p for p in archivos if p.suffix.lower() in (".jpg", ".jpeg", ".png")]
    log(f"cola: {len(jsons)} JSON, {len(fotos)} fotos")
    if not archivos:
        return 0
    try:
        clave = Path(a.clave_archivo).read_text().strip()
    except OSError:
        log(f"sin clave en {a.clave_archivo}: no se envía nada")
        return 1

    cli = Cliente(a.url.rstrip("/"), clave)
    try:
        for p in jsons:
            enviar_json(cli, p, zona)
        for p in fotos:
            enviar_foto(cli, p, zona)
    except SinConexion:
        log("sin conexión estable con la API: se detiene, lo pendiente sigue en la cola")
    except ClaveRechazada as e:
        log(f"clave rechazada (HTTP {e}): se detiene, la cola queda intacta")
    quedan = sum(1 for p in cola.glob("*") if p.is_file())
    log(f"listo: {len(archivos) - quedan} resueltos, {quedan} en cola")
    return 0 if quedan == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
