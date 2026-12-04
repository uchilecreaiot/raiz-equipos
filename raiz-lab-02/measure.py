#!/usr/bin/env python3
"""raiz-lab-02: read 2 x DS18B20 (GPIO 4, pin 7) and a DHT22 (GPIO 17, pin 11) and send them to Rouze.

Run every 15 min by raiz-sensors.timer. The sensors are read through the kernel drivers enabled in
/boot/firmware/config.txt (dtoverlay=w1-gpio,gpiopin=4 and dtoverlay=dht11,gpiopin=17), so no
Python library is needed for them. The three sensors are read in parallel: a run takes as long as
the slowest one (the DHT22, which often needs retries).

Each reading is queued on disk with its timestamp and then everything pending is sent
(rouze_client.flush_readings). Which DS18B20 is at which depth is set in sensors.env, and the Rouze
code of each sensor in /etc/raiz/rouze.env.

    ./measure.py              measure, queue and send
    ./measure.py --dry-run    measure and print, without sending (also lists the probes found)
    ./measure.py --flush      only send what is already queued
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import rouze_client
from common import BASE_DIR, read_env_file, setup_logging

log = logging.getLogger("measure")

ONE_WIRE_DIR = Path("/sys/bus/w1/devices")
IIO_DIR = Path("/sys/bus/iio/devices")
#: Power-on value and bus error of a DS18B20: never real readings.
DS18B20_INVALID = {85.0, -127.0}
#: The DHT22 needs 2 s between reads.
DHT22_RETRY_SECONDS = 2.5
DHT22_ATTEMPTS = 6

#: Measurement name → the sensors.env key with the ROM id of its DS18B20.
SOIL_PROBES = {
    "SOIL_TEMPERATURE_10CM": "PROBE_10CM",
    "SOIL_TEMPERATURE_20CM": "PROBE_20CM",
}
ENCLOSURE_TEMPERATURE = "ENCLOSURE_TEMPERATURE"
ENCLOSURE_HUMIDITY = "ENCLOSURE_HUMIDITY"


def read_ds18b20(rom: str, attempts: int = 3) -> float | None:
    """Temperature in °C of one probe, or None. Checks the CRC and discards invalid values."""
    path = ONE_WIRE_DIR / rom / "w1_slave"
    for _ in range(attempts):
        try:
            crc_line, data_line = path.read_text().splitlines()[:2]
        except (OSError, ValueError):
            time.sleep(1)
            continue
        if crc_line.strip().endswith("YES") and "t=" in data_line:
            celsius = int(data_line.split("t=")[1]) / 1000
            if celsius not in DS18B20_INVALID:
                return round(celsius, 2)
        time.sleep(1)
    return None


def read_dht22() -> tuple[float, float] | None:
    """(°C, %RH) from the DHT22 through the kernel IIO driver, or None. The DHT22 fails often
    (EIO or timeout), so it is retried."""
    device = next(
        (
            candidate
            for candidate in IIO_DIR.glob("iio:device*")
            if (candidate / "name").exists() and (candidate / "name").read_text().startswith("dht11")
        ),
        None,
    )
    if device is None:
        return None
    for _ in range(DHT22_ATTEMPTS):
        try:
            celsius = int((device / "in_temp_input").read_text()) / 1000
            humidity = int((device / "in_humidityrelative_input").read_text()) / 1000
        except (OSError, ValueError):
            time.sleep(DHT22_RETRY_SECONDS)
            continue
        if -40 <= celsius <= 80 and 0 <= humidity <= 100:
            return round(celsius, 1), round(humidity, 1)
        time.sleep(DHT22_RETRY_SECONDS)
    return None


def take_measurements(probes: dict[str, str]) -> dict[str, float]:
    """Read every sensor at once (the 1-Wire bus and the DHT22 do not share pins)."""
    measurements: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=len(SOIL_PROBES) + 1) as pool:
        soil = {name: pool.submit(read_ds18b20, probes[key]) for name, key in SOIL_PROBES.items() if probes.get(key)}
        air = pool.submit(read_dht22)
        for name, future in soil.items():
            value = future.result()
            if value is None:
                log.warning("%s: no reading", name)
            else:
                measurements[name] = value
        enclosure = air.result()
    if enclosure is None:
        log.warning("DHT22: no reading")
    else:
        measurements[ENCLOSURE_TEMPERATURE], measurements[ENCLOSURE_HUMIDITY] = enclosure
    return measurements


def to_readings(
    measurements: dict[str, float], timestamp: str, settings: rouze_client.Settings
) -> list[rouze_client.Reading]:
    readings: list[rouze_client.Reading] = []
    for name, value in measurements.items():
        code = settings.sensor_code(name)
        if code is None:
            log.warning("%s: no SENSOR_%s in rouze.env; not sent", name, name)
            continue
        readings.append({"sensor": code, "value": value, "at": timestamp})
    return readings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="measure and print, without sending")
    mode.add_argument("--flush", action="store_true", help="only send what is already queued")
    args = parser.parse_args()
    setup_logging()

    if args.flush:
        return 0 if rouze_client.flush_readings(rouze_client.Settings.load()) else 1

    probes = read_env_file(BASE_DIR / "sensors.env")
    if args.dry_run:
        for probe in sorted(ONE_WIRE_DIR.glob("28-*")):
            print(f"probe {probe.name}: {read_ds18b20(probe.name)} °C")

    timestamp = datetime.now().astimezone().replace(microsecond=0).isoformat()
    measurements = take_measurements(probes)
    print(f"{timestamp} {measurements}")
    if args.dry_run:
        return 0 if measurements else 1

    settings = rouze_client.Settings.load()
    # To disk first: if sending fails, the readings stay queued for the next run.
    rouze_client.ReadingQueue().append(to_readings(measurements, timestamp, settings))
    flushed = rouze_client.flush_readings(settings)
    return 0 if flushed and measurements else 1


if __name__ == "__main__":
    sys.exit(main())
