// raiz-lab-03 — ESP32: mide los sensores cada 1 h y enciende la Raspberry Pi cada 3 h.
// Versión 2026-11-11. Cambios respecto de la anterior (CODIGO_ESP32_AUTOMATICO):
//  - "nodo" ahora es "raiz-lab-03" (mismo nombre en todo el sistema).
//  - Nuevo campo "min_uptime" en la raíz del JSON: la Pi calcula la hora exacta del historial.
//  - Si la Pi no confirma con ACK_DATA, las lecturas NO se borran: van en el ciclo siguiente.
//  - Un sensor que falla se manda como null (antes -99.9, que la base rechazaba).
//  - Los minutos se cuentan con un reloj de 64 bits: antes se reiniciaban a 0 a los 49,7 días.
//  - Los temporizadores no acumulan atraso y, si el historial se llena, se descarta lo más viejo.
#include <Arduino.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <DHT.h>
#include <esp_timer.h>

// =========================================================================
// 1. CONFIGURACIÓN DE TIEMPOS
// =========================================================================
// Terreno: datos cada 60 min y Raspberry cada 180 min (INTERVALO_FOTOS_MIN debe ser múltiplo
// de INTERVALO_DATOS_MIN). Para pruebas en mesa se pueden bajar, p. ej. 10 y 10.
const unsigned long INTERVALO_DATOS_MIN = 60;
const unsigned long INTERVALO_FOTOS_MIN = 180;

// Tiempo que espera la ESP32 tras recibir "APAGAR_SISTEMA" antes de cortar el relé
// (25 segundos permite que "sudo shutdown -h now" termine de apagar la Pi de forma segura)
const unsigned long ESPERA_CIERRE_LINUX_SEG = 25;

// Tiempo máximo de seguridad con la Raspberry encendida (si se cuelga, corta a los 6 min)
const unsigned long TIMEOUT_SEGURIDAD_RPI_MIN = 6;

const char *NODO = "raiz-lab-03";

// =========================================================================
// 2. DEFINICIÓN DE PINES (Ajusta según tu conexionado físico en la ESP32)
// =========================================================================
#define PIN_RELE_RPI      5   // Pin que activa el relé mecánico de 15A de la Raspberry Pi
#define PIN_ONEWIRE       7   // Pin de datos de las sondas de suelo DS18B20
#define PIN_DHT           6   // Pin de datos del sensor ambiental de caja (DHT22)
#define DHT_TYPE          DHT22

// Si tu módulo de relé se activa con HIGH deja true; si es activo en bajo cambia a false
const bool RELE_ACTIVO_HIGH = true;

// Pines UART hacia la Raspberry Pi (/dev/serial0). El JSON se manda también por el USB (Serial).
#define PIN_UART_RX       18
#define PIN_UART_TX       17

// =========================================================================
// 3. OBJETOS Y ALMACENAMIENTO INTERMEDIO
// =========================================================================
OneWire oneWire(PIN_ONEWIRE);
DallasTemperature sensoresSuelo(&oneWire);
DHT dht(PIN_DHT, DHT_TYPE);
HardwareSerial SerialPi(1); // UART1 dedicado hacia la Raspberry Pi

struct RegistroSensor {
  uint32_t minutosDesdeInicio;
  float temp_suelo_1;   // NAN = sin dato (se manda como null)
  float temp_suelo_2;
  float temp_caja;
  float hum_caja;
};

// Lecturas guardadas mientras la Raspberry está apagada. 24 = un día completo, por si la Pi
// falla varios ciclos seguidos. Si se llena, se descarta la más antigua.
const int MAX_HISTORIAL = 24;
RegistroSensor bufferHistorial[MAX_HISTORIAL];
int cantidadEnBuffer = 0;

// Variables de estado y temporizadores
unsigned long ultimoTiempoDatosMs = 0;
unsigned long ultimoTiempoFotoMs  = 0;
unsigned long tiempoEncendidoRpiMs = 0;

bool rpiEncendida = false;
bool ackRecibido  = false;
unsigned long ultimoEnvioJsonMs = 0;
String jsonActualParaEnviar = "";
RegistroSensor lecturaDelCiclo;  // la lectura "actual" del JSON en curso
int historialEnviado = 0;        // cuántas lecturas del buffer van en el JSON en curso

// =========================================================================
// FUNCIONES AUXILIARES
// =========================================================================
uint32_t minutosEncendida() {
  // esp_timer_get_time() cuenta microsegundos en 64 bits: no se reinicia (millis() sí, a los 49,7 días)
  return (uint32_t)(esp_timer_get_time() / 60000000LL);
}

void establecerRele(bool encender) {
  if (RELE_ACTIVO_HIGH) {
    digitalWrite(PIN_RELE_RPI, encender ? HIGH : LOW);
  } else {
    digitalWrite(PIN_RELE_RPI, encender ? LOW : HIGH);
  }
}

float redondear(float v, float factor) {
  return isnan(v) ? NAN : round(v * factor) / factor;
}

float leerSonda(int indice) {
  float t = sensoresSuelo.getTempCByIndex(indice);
  // -127 = sonda desconectada; 85 = valor de encendido del DS18B20 (lectura no lista)
  if (t == DEVICE_DISCONNECTED_C || t == 85.0) return NAN;
  return redondear(t, 100.0);
}

RegistroSensor leerSensores() {
  RegistroSensor reg;
  reg.minutosDesdeInicio = minutosEncendida();

  sensoresSuelo.requestTemperatures();
  reg.temp_suelo_1 = leerSonda(0);
  reg.temp_suelo_2 = leerSonda(1);

  reg.temp_caja = redondear(dht.readTemperature(), 10.0);
  reg.hum_caja  = redondear(dht.readHumidity(), 10.0);
  return reg;
}

void guardarEnHistorial(const RegistroSensor &r) {
  if (cantidadEnBuffer == MAX_HISTORIAL) {  // lleno: se descarta la más antigua
    for (int i = 1; i < MAX_HISTORIAL; i++) bufferHistorial[i - 1] = bufferHistorial[i];
    cantidadEnBuffer--;
    if (historialEnviado > 0) historialEnviado--;
  }
  bufferHistorial[cantidadEnBuffer++] = r;
}

// Saca del buffer las primeras n lecturas (las que la Pi ya recibió)
void quitarDelHistorial(int n) {
  if (n > cantidadEnBuffer) n = cantidadEnBuffer;
  for (int i = n; i < cantidadEnBuffer; i++) bufferHistorial[i - n] = bufferHistorial[i];
  cantidadEnBuffer -= n;
}

String num(float v, int decimales) {
  return isnan(v) ? String("null") : String(v, decimales);
}

String camposSensores(const RegistroSensor &r) {
  return "\"temp_suelo_1\":" + num(r.temp_suelo_1, 2) +
         ",\"temp_suelo_2\":" + num(r.temp_suelo_2, 2) +
         ",\"temp_caja\":" + num(r.temp_caja, 1) +
         ",\"hum_caja\":" + num(r.hum_caja, 1);
}

String construirJson(const RegistroSensor &actual) {
  String json = "{\"nodo\":\"" + String(NODO) + "\"";
  json += ",\"min_uptime\":" + String(actual.minutosDesdeInicio);
  json += "," + camposSensores(actual);

  // Lecturas tomadas con la Pi apagada (o que la Pi no confirmó en ciclos anteriores)
  if (cantidadEnBuffer > 0) {
    json += ",\"historial\":[";
    for (int i = 0; i < cantidadEnBuffer; i++) {
      if (i > 0) json += ",";
      json += "{\"min_uptime\":" + String(bufferHistorial[i].minutosDesdeInicio) + "," +
              camposSensores(bufferHistorial[i]) + "}";
    }
    json += "]";
  }
  json += "}";
  return json;
}

void iniciarCicloRaspberry(const RegistroSensor &lecturaActual) {
  lecturaDelCiclo = lecturaActual;
  historialEnviado = cantidadEnBuffer;
  jsonActualParaEnviar = construirJson(lecturaActual);
  ackRecibido = false;
  rpiEncendida = true;
  tiempoEncendidoRpiMs = millis();
  ultimoEnvioJsonMs = 0;
  // Descarta lo que haya quedado en los puertos (p. ej. un APAGAR_SISTEMA repetido del ciclo anterior)
  while (Serial.available()) Serial.read();
  while (SerialPi.available()) SerialPi.read();

  establecerRele(true); // Enciende el relé de 15A (Raspberry Pi + Módem 4G)
}

void apagarRaspberryConSeguridad() {
  establecerRele(false); // Corta la energía del relé
  rpiEncendida = false;
  if (ackRecibido) {
    // La Pi guardó el JSON: se borra solo lo que iba en él
    quitarDelHistorial(historialEnviado);
  } else {
    // La Pi no lo recibió: la lectura del ciclo pasa al historial y todo va en el próximo
    guardarEnHistorial(lecturaDelCiclo);
  }
  historialEnviado = 0;
  ackRecibido = false;
}

void procesarComandoSerial(String linea) {
  linea.trim();
  if (linea.indexOf("ACK_DATA") >= 0) {
    ackRecibido = true;
  }
  if (linea.indexOf("APAGAR_SISTEMA") >= 0 && rpiEncendida) {
    // Espera 25 segundos para que la Raspberry Pi finalice "sudo shutdown -h now"
    delay(ESPERA_CIERRE_LINUX_SEG * 1000UL);
    apagarRaspberryConSeguridad();
  }
}

// =========================================================================
// 4. SETUP Y LOOP PRINCIPAL
// =========================================================================
void setup() {
  pinMode(PIN_RELE_RPI, OUTPUT);
  establecerRele(false);

  // Inicializa ambos puertos seriales a 115200 para garantizar comunicación
  Serial.begin(115200);
  SerialPi.begin(115200, SERIAL_8N1, PIN_UART_RX, PIN_UART_TX);

  sensoresSuelo.begin();
  dht.begin();

  delay(2000); // Estabilización inicial de sensores

  // Primer ciclo inmediato al energizar o presionar RESET (sin historial: la memoria parte vacía)
  RegistroSensor lecturaInicial = leerSensores();
  ultimoTiempoDatosMs = millis();
  ultimoTiempoFotoMs  = ultimoTiempoDatosMs;
  iniciarCicloRaspberry(lecturaInicial);
}

void loop() {
  unsigned long ahoraMs = millis();
  const unsigned long intervaloDatosMs = INTERVALO_DATOS_MIN * 60000UL;
  const unsigned long intervaloFotosMs = INTERVALO_FOTOS_MIN * 60000UL;

  // A. Si la Raspberry Pi está encendida, gestionar comunicación UART y corte de energía
  if (rpiEncendida) {
    // 1. Enviar el JSON cada 2 segundos hasta que la Raspberry responda "ACK_DATA"
    if (!ackRecibido && (ahoraMs - ultimoEnvioJsonMs >= 2000UL)) {
      ultimoEnvioJsonMs = ahoraMs;
      Serial.println(jsonActualParaEnviar);
      SerialPi.println(jsonActualParaEnviar);
    }

    // 2. Escuchar respuestas ("ACK_DATA" o "APAGAR_SISTEMA") en ambos puertos UART
    while (Serial.available()) {
      procesarComandoSerial(Serial.readStringUntil('\n'));
    }
    while (SerialPi.available()) {
      procesarComandoSerial(SerialPi.readStringUntil('\n'));
    }

    // 3. Corte de seguridad si la Raspberry Pi lleva más de 6 minutos encendida sin responder
    if (rpiEncendida && (millis() - tiempoEncendidoRpiMs >= (TIMEOUT_SEGURIDAD_RPI_MIN * 60000UL))) {
      apagarRaspberryConSeguridad();
    }
    ahoraMs = millis();  // la espera de APAGAR_SISTEMA pudo tomar 25 s
  }

  // B. Temporizador de toma de datos y encendido de la Raspberry
  if (ahoraMs - ultimoTiempoDatosMs >= intervaloDatosMs) {
    ultimoTiempoDatosMs += intervaloDatosMs;  // sumar el intervalo (no "= ahora") evita acumular atraso
    RegistroSensor nuevaLectura = leerSensores();

    bool tocaRaspberry = (ahoraMs - ultimoTiempoFotoMs >= intervaloFotosMs);
    if (tocaRaspberry) {
      ultimoTiempoFotoMs += intervaloFotosMs;
    }
    if (tocaRaspberry && !rpiEncendida) {
      iniciarCicloRaspberry(nuevaLectura);
    } else {
      // Solo guardar en memoria (la Raspberry sigue apagada ahorrando batería).
      // Si justo tocaba Raspberry pero sigue encendida, la lectura tampoco se pierde.
      guardarEnHistorial(nuevaLectura);
    }
  }

  delay(50);
}
