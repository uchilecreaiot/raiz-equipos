# Raíz 4.0 — código de los equipos

Scripts que corren en los prototipos Raíz 4.0 (Raspberry Pi 4 y ESP32). Una carpeta por equipo; el
nombre de la carpeta es el mismo que el hostname, el nombre en Tailscale y el código del sensor en
la API de telemetría (`telemetria.rouze.cl`).

Copia tomada el 2026-12-02 desde `/opt/raiz-src/equipos/` en `uchilecrea-microserver`, que sigue
siendo la referencia del servidor.

## raiz-lab-02 — cámara de rizotrón + sensores

Raspberry Pi 4 con cámara ov5647, relé de luz (GPIO 26), 2 × DS18B20 en GPIO 4 (pin 7) y DHT22 en
GPIO 17 (pin 11). Enchufada y con Wi-Fi. En la Pi los archivos van en `~/raiz-camera/` y las
unidades systemd en `/etc/systemd/system/`.

| Archivo | Qué hace |
|---|---|
| `medir.py` | Lee los sensores (drivers del kernel: `w1-gpio` y `dht11`) y envía a Rouze (`raiz-agente medir`) y a BioGrow por MQTT |
| `raiz-sensores.timer` / `.service` | Ejecutan `medir.py` cada 15 min (:00, :15, :30, :45) |
| `sensores.env.example` | Qué DS18B20 está a 10 cm y cuál a 20 cm |
| `biogrow-mqtt.env.example` | Conexión MQTT a BioGrow (la contraseña no se versiona) |
| `capture.sh` | Foto cada 3 h: luz, captura, enderezado y cola para Rouze y BioGrow |
| `raiz-capture.timer` | Ejecuta `capture.sh` a las 00, 03, …, 21 h |
| `rectify.py` | Endereza y recorta la foto al marco del rizotrón |
| `config.env` | Vértices del marco, giro, pin del relé y resolución |
| `biogrow_send.py` | Sube las fotos a BioGrow por HTTPS (`POST /api/scans`) |
| `biogrow-send.timer` / `.service` | Reintentan las fotos pendientes a BioGrow cada 15 min |
| `glare_test.py` | Prueba usada para elegir contraste y exposición contra el reflejo de las LED |

Requiere en `/boot/firmware/config.txt`:

```
dtoverlay=w1-gpio,gpiopin=4
dtoverlay=dht11,gpiopin=17
```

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
`/etc/raiz/ingesta.key` (Rouze), `biogrow.env` (BioGrow fotos) y `biogrow-mqtt.env` (BioGrow MQTT).
El `.gitignore` los excluye.
