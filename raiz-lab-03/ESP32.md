# raiz-lab-03: ESP32

Firmware: `esp32_raiz_lab_03/esp32_raiz_lab_03.ino` (Arduino, librerías OneWire, DallasTemperature y DHT). Se carga a la ESP32 con el Arduino IDE; desde los servidores no se puede.

## Cómo funciona
- Mide los 4 sensores **cada 1 hora** y guarda cada lectura en memoria (hasta 24).
- Cada 3 horas enciende la Raspberry Pi (relé) y le manda por UART (`/dev/serial0`, 115200) una línea JSON cada 2 s hasta que la Pi responde `ACK_DATA`. Con `APAGAR_SISTEMA` espera 25 s y corta el relé; si la Pi no responde, corta a los 6 min.
- Al energizarla o hacer RESET hace un ciclo inmediato: ese JSON llega **sin historial** (la memoria parte vacía). Es normal.
- Resultado en la base: una lectura por hora, 24 al día.

```json
{"nodo":"raiz-lab-03","min_uptime":3120,
 "temp_suelo_1":24.88,"temp_suelo_2":25.0,"temp_caja":25.1,"hum_caja":51.5,
 "historial":[
  {"min_uptime":3000,"temp_suelo_1":23.69,"temp_suelo_2":23.75,"temp_caja":24.5,"hum_caja":58.1},
  {"min_uptime":3060,"temp_suelo_1":24.63,"temp_suelo_2":null,"temp_caja":25.7,"hum_caja":56.9}
 ]}
```
`min_uptime` = minutos desde que se encendió la ESP32. La Pi fecha cada lectura del historial como hora del ciclo − (`min_uptime` de la raíz − `min_uptime` de la lectura). Un sensor que falla va como `null`.

## Versión 2026-11-11 (cambios respecto de CODIGO_ESP32_AUTOMATICO)
- `nodo` = `raiz-lab-03` y `min_uptime` en la raíz: horas exactas (calidad 0) en vez de estimadas (calidad 2).
- Sin `ACK_DATA` no se borra nada: la lectura del ciclo pasa al historial y todo va en el ciclo siguiente. Antes se perdía.
- Sensor caído = `null` (antes `-99.9`, que la API rechaza por rango). El 85 °C de arranque del DS18B20 también va como `null`.
- Minutos con reloj de 64 bits (`esp_timer_get_time`): `millis()` vuelve a 0 a los 49,7 días.
- Temporizadores sin atraso acumulado; historial lleno descarta lo más antiguo; si toca encender la Pi y sigue encendida, la lectura se guarda en vez de perderse; se limpia el puerto al iniciar cada ciclo.
- Probado compilando contra stubs de Arduino y simulando 48 h (incluido un ciclo sin ACK). Falta probarlo en la placa.

## Diagnóstico del historial vacío (revisado el 2026-11-11, 47 JSON)
Los 23 JSON sin historial no eran una falla: 21 son de las pruebas del 7 y 8 de noviembre (ciclos cada pocos minutos) y 2 son el primer ciclo después de reiniciar la ESP32 (9-nov y 11-nov 14:10). En régimen normal, todos traen sus 2 lecturas, 60 min entre sí, sin huecos.

La Pi acepta los dos formatos: con el firmware anterior sigue estimando las horas (calidad 2) y descarta `-99.9`.

Que `temp_suelo_1` (índice 0 del bus OneWire) sea la sonda de 10 cm es un supuesto: el orden lo da la dirección de cada sonda, no el cable. Si es al revés, se corrige en `enviar_api.py` (`CANALES`).
