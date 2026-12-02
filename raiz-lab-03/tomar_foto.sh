#!/bin/bash
# ===============================================================
# RAIZ 4.0 - Captura Automática + Sensores ESP32 + Envío a la API de telemetría (HTTPS)
# Nodo: raiz-lab-03 (Sensor Sony IMX500 AI Camera - Nativo 4:3 4056x3040)
# ===============================================================

LOG_FILE="$HOME/client/ultimo_ciclo.log"
exec > >(tee -a "$LOG_FILE") 2>&1

NODE_NAME="raiz-lab-03"
GPIO_PIN=26
GPIO_APAGADO=21
PUERTO_ESP32="/dev/serial0"
INTERFAZ_4G="wwan0"
MODEM_DEV="/dev/cdc-wdm0"
APN="imovil.entelpcs.cl"

TIMESTAMP=$(date +"%Y-%m-%d_%H-%M-%S")
# Segundos desde el arranque al empezar: sirven para corregir la hora si NTP sincroniza después
read -r UPTIME_INICIO _ < /proc/uptime
# Cola de envío: cada archivo queda aquí hasta que la API confirma que lo recibió
DIR_PENDING="$HOME/client/pending"
ARCHIVO_FOTO="${DIR_PENDING}/pending_${NODE_NAME}_${TIMESTAMP}.jpg"
ARCHIVO_JSON="${DIR_PENDING}/sensores_${NODE_NAME}_${TIMESTAMP}.json"

# API de telemetría por HTTPS (https://telemetria.rouze.cl; no usa Tailscale)
ENVIAR_API="$HOME/client/enviar_api.py"
CLAVE_API="$HOME/.config/raiz/ingesta.key"

WIDTH=1440
HEIGHT=1080
QUALITY=100

APAGAR_AL_FINAL=true
PERMITIR_APAGADO_CON_SSH=false

mkdir -p "$DIR_PENDING"
pinctrl set $GPIO_APAGADO op dl 2>/dev/null || raspi-gpio set $GPIO_APAGADO op dl 2>/dev/null

echo ""
echo "================================================="
echo "  RAIZ 4.0 - Ciclo Automático ($NODE_NAME) - $(date)"
echo "================================================="

# 0. Recibir JSON de sensores desde la ESP32 por UART (/dev/serial0)
if [ -e "$PUERTO_ESP32" ]; then
    echo "[INFO] Escuchando sensores desde la ESP32 en $PUERTO_ESP32..."
    python3 - <<PYEOF
import serial, time, json

puerto = "$PUERTO_ESP32"
archivo_salida = "$ARCHIVO_JSON"
timestamp = "$TIMESTAMP"

try:
    ser = serial.Serial(puerto, 115200, timeout=2)
    ser.reset_input_buffer()
    inicio = time.time()
    recibido = False
    while time.time() - inicio < 30:
        linea = ser.readline().decode('utf-8', errors='ignore').strip()
        if linea.startswith("{") and linea.endswith("}"):
            try:
                datos = json.loads(linea)
            except ValueError:
                continue  # línea cortada (el puerto se abrió a mitad de un envío): la ESP32 la repite en 2 s
            datos["timestamp"] = timestamp
            with open(archivo_salida, "w") as f:
                json.dump(datos, f, indent=2)
            for _ in range(3):
                ser.write(b"ACK_DATA\n")
                ser.flush()
                time.sleep(0.2)
            print(f"[OK] JSON recibido desde ESP32: {datos}")
            recibido = True
            break
    ser.close()
    if not recibido:
        print("[WARN] No llegó JSON de la ESP32 en 30s.")
except Exception as e:
    print(f"[ERROR] Falló lectura serial: {e}")
PYEOF
fi
# La Pi solo se apaga sola si la encendió la ESP32 (llegó su JSON); ver paso 5
if [ -f "$ARCHIVO_JSON" ]; then ESP32_OK=true; else ESP32_OK=false; fi

# 1. Encender relé de iluminación
pinctrl set $GPIO_PIN op dh 2>/dev/null || raspi-gpio set $GPIO_PIN op dh 2>/dev/null
sleep 1

# 2. Captura nativa 4056x3040
rpicam-still \
    --output "$ARCHIVO_FOTO" \
    --mode 4056:3040 \
    --width "$WIDTH" \
    --height "$HEIGHT" \
    --quality "$QUALITY" \
    --nopreview \
    --timeout 4000 \
    --denoise cdn_hq \
    --sharpness 1.2

# 3. Apagar relé de iluminación
pinctrl set $GPIO_PIN op dl 2>/dev/null || raspi-gpio set $GPIO_PIN op dl 2>/dev/null

if [ ! -f "$ARCHIVO_FOTO" ]; then
    echo "[ERROR] No se pudo generar la fotografía."
else
    echo "[OK] Fotografía capturada correctamente: $(basename "$ARCHIVO_FOTO")"
fi

# 4. Activar módem 4G SIM7600SA con MTU 1360
if [ -e "$MODEM_DEV" ]; then
    echo "[INFO] Inicializando módem 4G ($INTERFAZ_4G)..."
    sleep 5
    sudo qmicli -d $MODEM_DEV --dms-set-operating-mode='online' >/dev/null 2>&1
    sleep 2
    sudo ip link set $INTERFAZ_4G down 2>/dev/null
    echo 'Y' | sudo tee /sys/class/net/$INTERFAZ_4G/qmi/raw_ip >/dev/null 2>&1
    sudo ip link set dev $INTERFAZ_4G mtu 1360 up
    sudo sysctl -w net.ipv6.conf.$INTERFAZ_4G.disable_ipv6=1 >/dev/null 2>&1
    sleep 2

    WDS_OUT=$(sudo qmicli -d $MODEM_DEV --wds-start-network="apn='${APN}',ip-type=4" --client-no-release-cid 2>&1)
    CID=$(echo "$WDS_OUT" | awk -F"'" '/CID:/ {print $2}')
    PDH=$(echo "$WDS_OUT" | awk -F"'" '/Packet data handle:/ {print $2}')
    sleep 2

    sudo udhcpc -i $INTERFAZ_4G -q >/dev/null 2>&1
    IP_4G=$(ip -4 addr show dev $INTERFAZ_4G 2>/dev/null | awk '/inet / {print $2}' | head -n1)
    GW_4G=$(ip -4 route show dev $INTERFAZ_4G 2>/dev/null | awk '/default/ {print $3}' | head -n1)

    if [ -n "$IP_4G" ]; then
        echo "[OK] Módem 4G conectado con IP: $IP_4G"
        sudo ip route del default dev $INTERFAZ_4G 2>/dev/null
        sudo ip route add default ${GW_4G:+via $GW_4G} dev $INTERFAZ_4G metric 500 2>/dev/null
        grep -q "8.8.8.8" /etc/resolv.conf || echo "nameserver 8.8.8.8" | sudo tee -a /etc/resolv.conf >/dev/null
    else
        echo "[WARN] El módem 4G no obtuvo dirección IP. Se usará Wi-Fi si está disponible."
    fi
else
    echo "[WARN] No se detectó $MODEM_DEV. Usando red Wi-Fi."
fi

# 4b. Hora real de la captura. La Pi no tiene reloj con batería: al encender parte con la hora del
#     último apagado y solo la corrige cuando NTP sincroniza, que con 4G ocurre después de la foto.
#     Se espera la sincronización (máx. 30 s) y se recalcula: ahora - (uptime_ahora - uptime_inicio).
HORA_OK=false
# wwan0 se levanta a mano (no por NetworkManager): timesyncd no se entera; se le pide reintentar ya
[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] || sudo systemctl restart systemd-timesyncd
for _ in $(seq 30); do
    [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] && { HORA_OK=true; break; }
    sleep 1
done
EPOCH_CAPTURA=$(date -d "${TIMESTAMP:0:10} ${TIMESTAMP:11:2}:${TIMESTAMP:14:2}:${TIMESTAMP:17:2}" +%s)
if [ "$HORA_OK" = true ]; then
    read -r UPTIME_AHORA _ < /proc/uptime
    EPOCH_REAL=$(awk -v n="$(date +%s)" -v a="$UPTIME_AHORA" -v b="$UPTIME_INICIO" 'BEGIN { printf "%d", n - (a - b) + 0.5 }')
    DESFASE=$(( EPOCH_REAL - EPOCH_CAPTURA ))
    if [ "${DESFASE#-}" -gt 60 ]; then
        NUEVO_TS=$(date -d "@$EPOCH_REAL" +"%Y-%m-%d_%H-%M-%S")
        echo "[AVISO] Reloj desfasado ${DESFASE}s al capturar: $TIMESTAMP -> $NUEVO_TS"
        for f in "$ARCHIVO_FOTO" "$ARCHIVO_JSON"; do
            [ -f "$f" ] && mv "$f" "${f/$TIMESTAMP/$NUEVO_TS}"
        done
        ARCHIVO_FOTO="${ARCHIVO_FOTO/$TIMESTAMP/$NUEVO_TS}"
        ARCHIVO_JSON="${ARCHIVO_JSON/$TIMESTAMP/$NUEVO_TS}"
        TIMESTAMP="$NUEVO_TS"
        EPOCH_CAPTURA="$EPOCH_REAL"
    fi
else
    echo "[WARN] NTP no sincronizó: la hora de esta captura puede estar desfasada."
fi
# Fecha con zona horaria y estado del reloj dentro del JSON (la API los usa; calidad=1 si dudosa)
if [ -f "$ARCHIVO_JSON" ]; then
    JSON="$ARCHIVO_JSON" TS="$TIMESTAMP" FECHA="$(date -d "@$EPOCH_CAPTURA" --iso-8601=seconds)" SYNC="$HORA_OK" \
    python3 -c '
import json, os
p = os.environ["JSON"]
d = json.load(open(p))
d.update(timestamp=os.environ["TS"], fecha=os.environ["FECHA"], hora_sincronizada=os.environ["SYNC"] == "true")
json.dump(d, open(p, "w"), indent=2)
' || echo "[WARN] No se pudo anotar la fecha en el JSON."
fi

# 4b2. Encolar también para BIOGROW (si hay client/biogrow.env): copia la foto de este ciclo antes
#      de que enviar_api.py se la lleve, y la recorta con los mismos vértices fijados en
#      win.rouze.cl (RECTIFY_CORNERS en biogrow.env; mismo criterio que rouze-winbox, ver
#      rectify.py). La foto que va a la API de telemetría NO se toca: esa la recorta rouze-winbox
#      al mostrarla, y si llegara ya recortada se recortaría dos veces.
DIR_BIOGROW="$HOME/client/biogrow_pending"
BIOGROW_SEND="$HOME/client/biogrow_send.py"
RECTIFY_PY="$HOME/client/rectify.py"
if [ -f "$ARCHIVO_FOTO" ] && [ -f "$HOME/client/biogrow.env" ]; then
    set -a; . "$HOME/client/biogrow.env"; set +a
    mkdir -p "$DIR_BIOGROW"
    NOMBRE_FOTO="$(basename "$ARCHIVO_FOTO")"
    if [ -n "${RECTIFY_CORNERS:-}" ] && [ -f "$RECTIFY_PY" ]; then
        if python3 "$RECTIFY_PY" "$ARCHIVO_FOTO" "$DIR_BIOGROW/$NOMBRE_FOTO" \
            --corners "$RECTIFY_CORNERS" --rotate "${RECTIFY_ROTATE:-0}"; then
            :
        else
            echo "[AVISO] No se pudo recortar para BIOGROW; se envía la foto completa."
            cp "$ARCHIVO_FOTO" "$DIR_BIOGROW/$NOMBRE_FOTO"
        fi
    else
        cp "$ARCHIVO_FOTO" "$DIR_BIOGROW/$NOMBRE_FOTO"
    fi
    FECHA_ISO="$(date -d "@$EPOCH_CAPTURA" --iso-8601=seconds)" python3 -c '
import json, os, sys
json.dump({"captured_at": os.environ["FECHA_ISO"]}, open(sys.argv[1], "w"))
' "$DIR_BIOGROW/${NOMBRE_FOTO%.jpg}.json"
fi
if [ -f "$BIOGROW_SEND" ]; then
    echo "[INFO] Enviando a BIOGROW..."
    timeout 120 python3 "$BIOGROW_SEND" || echo "[AVISO] BIOGROW incompleto; reintenta el próximo ciclo."
fi

# 4c. Enviar la cola a la API de telemetría (lo pendiente de ciclos anteriores incluido)
if [ -f "$ENVIAR_API" ] && [ -f "$CLAVE_API" ]; then
    echo "[INFO] Enviando a la API de telemetría..."
    TX_4G_INI=$(cat /sys/class/net/$INTERFAZ_4G/statistics/tx_bytes 2>/dev/null || echo 0)
    TX_WIFI_INI=$(cat /sys/class/net/wlan0/statistics/tx_bytes 2>/dev/null || echo 0)
    timeout 600 python3 "$ENVIAR_API" --cola "$DIR_PENDING" --clave-archivo "$CLAVE_API" \
        || echo "[WARN] Envío incompleto. Lo pendiente queda en $DIR_PENDING para el próximo ciclo."
    TX_4G_FIN=$(cat /sys/class/net/$INTERFAZ_4G/statistics/tx_bytes 2>/dev/null || echo 0)
    TX_WIFI_FIN=$(cat /sys/class/net/wlan0/statistics/tx_bytes 2>/dev/null || echo 0)
    echo "[INFO] Datos enviados: SIM $(( (TX_4G_FIN - TX_4G_INI) / 1024 )) KB | Wi-Fi $(( (TX_WIFI_FIN - TX_WIFI_INI) / 1024 )) KB"
else
    echo "[WARN] Falta $ENVIAR_API o la clave $CLAVE_API: no se envía nada."
fi

# 5. Cerrar sesión 4G y apagar limpiamente avisando a la ESP32 por UART y GPIO 21
if [ "$APAGAR_AL_FINAL" = true ]; then
    # Solo cuentan las sesiones remotas (who las muestra con "(IP)"). El inicio de sesión
    # automático del escritorio (seat0, tty1, ":0") no cuenta: antes impedía apagar en todos los ciclos.
    SESIONES_REMOTAS=$(who | grep -E '\([^:)][^)]*\)$')
    if [ -n "$SESIONES_REMOTAS" ] && [ "$PERMITIR_APAGADO_CON_SSH" = false ]; then
        echo "[AVISO] Sesión SSH activa detectada. No se apagará la Raspberry Pi:"
        echo "$SESIONES_REMOTAS"
    elif [ "$ESP32_OK" != true ]; then
        # Sin datos de la ESP32 lo más probable es que la Pi esté enchufada directo y no por el relé
        # (trabajo en mesa): se queda encendida. Si sí era el relé, la ESP32 la corta a los 6 min.
        echo "[AVISO] La ESP32 no envió datos en este ciclo. No se apagará la Raspberry Pi."
    else
        if [ -n "$PDH" ] && [ -n "$CID" ]; then
            sudo qmicli -d $MODEM_DEV --wds-stop-network="$PDH" --client-cid="$CID" >/dev/null 2>&1
        fi

        echo "[INFO] Enviando orden APAGAR_SISTEMA a la ESP32 por UART ($PUERTO_ESP32)..."
        if [ -e "$PUERTO_ESP32" ]; then
            python3 - <<PYEOF
import serial, time
try:
    ser = serial.Serial("$PUERTO_ESP32", 115200, timeout=1)
    for _ in range(4):
        ser.write(b"APAGAR_SISTEMA\n")
        ser.flush()
        time.sleep(0.3)
    ser.close()
except Exception as e:
    print(f"[WARN] Error enviando APAGAR_SISTEMA por UART: {e}")
PYEOF
        fi

        pinctrl set $GPIO_APAGADO op dh 2>/dev/null || raspi-gpio set $GPIO_APAGADO op dh 2>/dev/null
        sleep 2
        pinctrl set $GPIO_APAGADO op dl 2>/dev/null || raspi-gpio set $GPIO_APAGADO op dl 2>/dev/null

        echo "[OK] Apagando sistema operativo Raspberry Pi ($(date))..."
        sync
        sudo shutdown -h now
    fi
fi
