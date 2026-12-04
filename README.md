# Raíz 4.0 — código de los equipos

Scripts que corren en los prototipos Raíz 4.0 (Raspberry Pi 4 y ESP32). Una carpeta por equipo; el
nombre de la carpeta es el mismo que el hostname, el nombre en Tailscale y el código del sensor en
la API de telemetría (`telemetria.rouze.cl`).

Copia tomada el 2026-12-02 desde `/opt/raiz-src/equipos/` en `uchilecrea-microserver`, que sigue
siendo la referencia del servidor.

## raiz-lab-02 — rhizotron camera + sensors

Raspberry Pi 4 with an ov5647 camera, a light relay (GPIO 26), 2 × DS18B20 on GPIO 4 (pin 7) and a
DHT22 on GPIO 17 (pin 11). Mains powered, on Wi-Fi. On the Pi the files live in `~/raiz-camera/`
and the systemd units in `/etc/systemd/system/`. Everything is sent straight to Rouze
(`win.rouze.cl`) with the device's own key: readings over MQTT (HTTPS fallback), photos over
HTTPS. Contract in `docs/mqtt.md` of rouze-winbox. BioGrow IoT receives the photos only.

| File | Purpose |
|---|---|
| `measure.py` | Reads the sensors in parallel (kernel drivers `w1-gpio` and `dht11`), queues the readings with their timestamp and sends them |
| `capture.py` | Light on, photo, light off, rectify, queue for every destination and upload |
| `upload_photos.py` | Uploads the queued photos to each destination, one queue per destination |
| `rouze_client.py` | Rouze client: settings, on-disk reading queue, MQTT publish, HTTPS readings and photo upload |
| `biogrow_client.py` | BioGrow client: photo upload only |
| `https_client.py` | Shared HTTPS POST, multipart encoding and error mapping |
| `common.py` | Shared paths, env-file parsing, logging and the single-instance lock |
| `rectify.py` | Rectifies and crops the photo to the rhizotron frame |
| `glare_test.py` | Compares light and camera settings against the LED glare (nothing is sent) |
| `config.env` | Frame corners, rotation, relay pin and resolution |
| `sensors.env.example` | Which DS18B20 is at 10 cm and which at 20 cm (copy to `sensors.env`) |
| `rouze.env.example` | Device, key, broker and the Rouze code of each sensor (goes to `/etc/raiz/rouze.env`) |
| `biogrow.env.example` | BioGrow URL and token (goes to `/etc/raiz/biogrow.env`; without it BioGrow is off) |
| `raiz-sensors.timer` / `.service` | Run `measure.py` every 15 min (:00, :15, :30, :45) |
| `raiz-capture.timer` / `.service` | Run `capture.py` at 00, 03, …, 21 h |
| `upload-photos.timer` / `.service` | Retry queued photos for both destinations every 15 min |

Requires in `/boot/firmware/config.txt`:

```
dtoverlay=w1-gpio,gpiopin=4
dtoverlay=dht11,gpiopin=17
```

Python packages: `python3-numpy`, `python3-pil`, `python3-gpiozero`, `python3-paho-mqtt` (2.x).

### Setup

1. In Rouze: create the RAÍZ4.0 device pushed by the device and keep its key; create its five own
   sensors (soil temperature at 10 and 20 cm, enclosure temperature and humidity, and one
   classified as Scanner) and link them in its Variables tab.
2. On the Pi: copy `rouze.env.example` to `/etc/raiz/rouze.env` (owner `uchilecrea`, `0600`) and
   fill it in; move `~/raiz-camera/biogrow.env` to `/etc/raiz/biogrow.env` (same owner and mode,
   same `BIOGROW_URL` and `BIOGROW_TOKEN`); copy `sensors.env.example` to
   `~/raiz-camera/sensors.env`; copy the scripts to
   `~/raiz-camera/` and the units to `/etc/systemd/system/`.
3. Replace the old units: `systemctl disable --now raiz-sensores.timer biogrow-send.timer`, delete
   their files and the old scripts, then
   `systemctl daemon-reload && systemctl enable --now raiz-sensors.timer raiz-capture.timer upload-photos.timer`.
4. Check with `./measure.py --dry-run`, then `./measure.py`, and a photo with `./capture.py`.
5. Stop using `raiz-agente` on this device.

Whatever cannot be sent stays in `outbox/`: `readings.jsonl` (readings with their timestamp),
`rouze/` and `biogrow/` (photos; `biogrow/` is the same queue the old uploader used, so its pending
photos carry over). Rejected items go to `rejected_readings.jsonl`, `rouze_rejected/` and
`biogrow_rejected/`.
`./measure.py --flush` and `./upload_photos.py --status` send or list what is pending.

## raiz-lab-03 — ESP32 + Raspberry Pi con 4G

La ESP32 mide cada 1 h y enciende la Pi cada 3 h; la Pi saca la foto, recibe las lecturas por UART,
envía por 4G y se apaga. En la Pi los archivos van en `~/client/`.

| Archivo | Qué hace |
|---|---|
| `esp32_raiz_lab_03/esp32_raiz_lab_03.ino` | Firmware de la ESP32 (Arduino IDE; la carpeta debe llamarse igual que el `.ino`) |
| `ESP32.md` | Funcionamiento del firmware y formato del JSON |
| `tomar_foto.sh` | Ciclo completo de la Pi (lo lanza cron `@reboot`) |
| `enviar_api.py` | Envía lecturas y fotos a Rouze, con cola y reintentos |
| `biogrow_send.py` | Sube las fotos a BioGrow por HTTPS (si existe `client/biogrow.env`) |
| `rectify.py` | Endereza la foto |

## Credenciales

Ninguna clave va en el repositorio. Cada Pi las guarda en archivos de acceso restringido:
`/etc/raiz/rouze.env` y `/etc/raiz/biogrow.env` (raiz-lab-02), `/etc/raiz/ingesta.key` y `biogrow.env` (raiz-lab-03).
El `.gitignore` los excluye.
