"""Direct upload to Rouze (win.rouze.cl) with the device's own key.

The contract is `docs/mqtt.md` in rouze-winbox:

- Readings: MQTT (`wss://mqtt.rouze.cl/mqtt`) topic `rouze/nodes/<device>/telemetry`, QoS 1, not retained, with
  `{"readings": [{"sensor", "value", "at"}]}`. When no broker is configured or it cannot be
  reached, the same body goes to `POST /api/ingest/telemetry`. Every reading carries its own
  timestamp, so readings are queued on disk first and nothing is lost while offline.
- Photos: `POST /api/scans` (multipart: `file`, `sensor`, `job_id`, `captured_at`, `trigger`),
  on behalf of the device's scanner sensor.

MQTT username is the device code and the password its key; HTTPS sends
`Authorization: Bearer <key>`. Settings live in /etc/raiz/rouze.env (see rouze.env.example).
HTTPS goes through https_client; only the standard library and paho-mqtt are needed.
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, TypedDict
from urllib.parse import urlsplit

import https_client
from common import FIRMWARE, OUTBOX_DIR, read_env_file, single_instance
from https_client import AuthError, RejectedError, TransientError

log = logging.getLogger("rouze")

CONFIG_PATH = Path(os.environ.get("ROUZE_ENV", "/etc/raiz/rouze.env"))
TOPIC_ROOT = "rouze/nodes"
#: The most readings Rouze accepts in one message.
MAX_READINGS_PER_MESSAGE = 5_000
#: Readings kept while offline (about a year at 4 readings every 15 min); older ones are dropped.
MAX_QUEUED_READINGS = 150_000
TIMEOUT_SECONDS = 30


class Reading(TypedDict):
    sensor: str
    value: float
    at: str


@dataclass(frozen=True)
class Settings:
    url: str
    device: str
    key: str
    #: The broker as `wss://host[:port]/path` (also ws://, mqtts:// or mqtt://); None: HTTPS only.
    mqtt_url: str | None
    #: Sensor codes in Rouze by name, from the `SENSOR_<NAME>` keys.
    sensors: dict[str, str]

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> Settings:
        values = read_env_file(path)
        missing = [key for key in ("ROUZE_URL", "ROUZE_DEVICE", "ROUZE_KEY") if key not in values]
        if missing:
            raise SystemExit(f"Missing {', '.join(missing)} in {path}")
        return cls(
            url=https_client.require_https(values["ROUZE_URL"], path),
            device=values["ROUZE_DEVICE"].upper(),
            key=values["ROUZE_KEY"],
            mqtt_url=values.get("MQTT_URL"),
            sensors={
                key.removeprefix("SENSOR_"): value.upper() for key, value in values.items() if key.startswith("SENSOR_")
            },
        )

    def sensor_code(self, name: str) -> str | None:
        return self.sensors.get(name)


@dataclass(frozen=True)
class Broker:
    host: str
    port: int
    tls: bool
    websockets: bool
    path: str

    #: Scheme → (default port, TLS, WebSocket).
    SCHEMES: ClassVar[dict[str, tuple[int, bool, bool]]] = {
        "wss": (443, True, True),
        "ws": (80, False, True),
        "mqtts": (8883, True, False),
        "mqtt": (1883, False, False),
    }

    @classmethod
    def parse(cls, url: str) -> Broker:
        parts = urlsplit(url)
        if parts.scheme not in cls.SCHEMES or not parts.hostname:
            raise TransientError(f"MQTT_URL must look like wss://host/path, not {url!r}")
        port, tls, websockets = cls.SCHEMES[parts.scheme]
        return cls(parts.hostname, parts.port or port, tls, websockets, parts.path or "/mqtt")


# --- reading queue --------------------------------------------------------------------------


class ReadingQueue:
    """Readings waiting to be sent, one JSON object per line."""

    def __init__(self, path: Path = OUTBOX_DIR / "readings.jsonl") -> None:
        self.path = path

    def append(self, readings: list[Reading]) -> None:
        """Add readings and make sure they reach the disk before returning."""
        if not readings:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as handle:
            handle.writelines(_json_line(reading) for reading in readings)
            handle.flush()
            os.fsync(handle.fileno())

    def load(self) -> list[Reading]:
        if not self.path.exists():
            return []
        readings: list[Reading] = []
        for line in self.path.read_text().splitlines():
            try:
                readings.append(json.loads(line))
            except json.JSONDecodeError:
                log.warning("skipping a truncated line in %s", self.path.name)
        if len(readings) > MAX_QUEUED_READINGS:
            log.warning("queue full: dropping %d oldest readings", len(readings) - MAX_QUEUED_READINGS)
        return readings[-MAX_QUEUED_READINGS:]

    def replace(self, readings: list[Reading]) -> None:
        """Atomically replace the queue with what is still pending."""
        if not readings:
            self.path.unlink(missing_ok=True)
            return
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text("".join(_json_line(reading) for reading in readings))
        os.replace(temporary, self.path)


def _json_line(item: Any) -> str:
    return json.dumps(item, separators=(",", ":")) + "\n"


def _batches(readings: list[Reading]) -> Iterator[list[Reading]]:
    for start in range(0, len(readings), MAX_READINGS_PER_MESSAGE):
        yield readings[start : start + MAX_READINGS_PER_MESSAGE]


def _telemetry_body(readings: list[Reading]) -> bytes:
    return json.dumps({"readings": readings}, separators=(",", ":")).encode()


# --- MQTT -----------------------------------------------------------------------------------


def publish_mqtt(settings: Settings, readings: list[Reading]) -> int:
    """Publish the device status and the readings in batches.

    Returns how many readings the broker acknowledged (PUBACK). Raises TransientError when the
    broker cannot be reached and AuthError when it refuses the device's credentials.
    """
    import paho.mqtt.client as mqtt

    if not settings.mqtt_url:
        raise TransientError("no MQTT_URL configured")
    broker = Broker.parse(settings.mqtt_url)
    topic = f"{TOPIC_ROOT}/{settings.device}"
    connected = threading.Event()
    result: list[Any] = []

    def on_connect(client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
        result.append(reason_code)
        connected.set()

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"{settings.device}-{uuid.uuid4().hex[:6]}",
        protocol=mqtt.MQTTv311,
        clean_session=True,
        transport="websockets" if broker.websockets else "tcp",
    )
    if broker.websockets:
        client.ws_set_options(path=broker.path)
    client.username_pw_set(settings.device, settings.key)
    if broker.tls:
        client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    client.on_connect = on_connect
    try:
        client.connect(broker.host, broker.port, keepalive=TIMEOUT_SECONDS)
    except OSError as error:
        raise TransientError(f"cannot reach {settings.mqtt_url}: {error}") from error
    client.loop_start()
    try:
        if not connected.wait(TIMEOUT_SECONDS):
            raise TransientError("the broker did not answer")
        if result and result[0].is_failure:
            raise AuthError(f"the broker refused {settings.device}: {result[0]}")
        status = {"online": True, "firmware": FIRMWARE}
        client.publish(f"{topic}/status", json.dumps(status), qos=1)
        acknowledged = 0
        for batch in _batches(readings):
            message = client.publish(f"{topic}/telemetry", _telemetry_body(batch), qos=1)
            message.wait_for_publish(TIMEOUT_SECONDS)
            if not message.is_published():
                break
            acknowledged += len(batch)
        return acknowledged
    finally:
        client.disconnect()
        client.loop_stop()


# --- HTTPS ----------------------------------------------------------------------------------


def _post(settings: Settings, path: str, body: bytes, content_type: str) -> dict[str, Any]:
    return https_client.post(settings.url + path, settings.key, body, content_type, "rouze")


def post_readings(settings: Settings, readings: list[Reading]) -> int:
    """Send readings by HTTPS, in batches. Returns how many Rouze accepted."""
    sent = 0
    for batch in _batches(readings):
        response = _post(settings, "/api/ingest/telemetry", _telemetry_body(batch), "application/json")
        if response.get("ignored"):
            log.warning("Rouze ignored %s readings (see Admin → Recepción)", response["ignored"])
        sent += len(batch)
    return sent


def upload_scan(settings: Settings, photo: Path, sensor: str, captured_at: str | None) -> dict[str, Any]:
    """Upload one photo on behalf of the scanner sensor `sensor`."""
    fields = {"sensor": sensor, "job_id": photo.stem, "trigger": "schedule"}
    if captured_at:
        fields["captured_at"] = captured_at
    body, content_type = https_client.multipart(fields, photo)
    return _post(settings, "/api/scans", body, content_type)


# --- flushing the queue ---------------------------------------------------------------------


def flush_readings(settings: Settings, queue: ReadingQueue | None = None) -> bool:
    """Send every queued reading: by MQTT when a broker is configured, by HTTPS otherwise or
    when MQTT fails. Returns True when nothing is left pending."""
    queue = queue or ReadingQueue()
    with single_instance("readings") as acquired:
        if not acquired:
            log.info("another run is already sending readings")
            return True
        pending = queue.load()
        if not pending:
            return True

        sent = 0
        if settings.mqtt_url:
            try:
                sent = publish_mqtt(settings, pending)
            except AuthError as error:
                log.error("%s", error)
                return False
            except (TransientError, ImportError) as error:
                log.warning("MQTT unavailable (%s); falling back to HTTPS", error)
        if sent < len(pending):
            try:
                sent += post_readings(settings, pending[sent:])
            except RejectedError as error:
                _set_aside(pending[sent:], str(error))
                sent = len(pending)
            except (TransientError, AuthError) as error:
                log.warning("HTTPS failed (%s); readings stay queued", error)

        queue.replace(pending[sent:])
        log.info("readings sent: %d, still queued: %d", sent, len(pending) - sent)
        return sent == len(pending)


def _set_aside(readings: list[Reading], reason: str) -> None:
    """Move a payload Rouze will never accept out of the queue, so it does not block the rest."""
    path = OUTBOX_DIR / "rejected_readings.jsonl"
    with path.open("a") as handle:
        handle.write(_json_line({"reason": reason, "readings": readings}))
    log.error("%s; %d readings set aside in %s", reason, len(readings), path.name)
