# Casa Residencial - Wokwi + ESP32 + MicroPython
# Arquitetura por classes (v3). Funcionalidades externas preservadas:
#   - Endpoints HTTP: /, /api/status, /led/{on,off}, /rele/{on,off},
#     /buzzer/{on,off}, /auto/{on,off}, /servo/<0..180>
#   - MQTT pub:  casa/data
#   - MQTT sub:  casa/cmd/{led,relay,rele,buzzer,servo,auto} + legados casa/{led,rele,buzzer,servo}
#   - Modo automatico: escuro + movimento liga LED+buzzer; temp >= cutoff liga rele.

import gc
import os
import time

import dht
import network
import socket
from machine import ADC, I2C, PWM, Pin, time_pulse_us

try:
    import ujson as json
except ImportError:
    import json

import config
from ssd1306 import SSD1306_I2C
from umqtt.simple import MQTTClient as UmqttClient


# ============================================================================
# Pinout - mapeamento GPIO do ESP32 DevKit C v4
# ============================================================================
class Pinout:
    DHT     = 15
    PIR     = 13
    LDR     = 34
    TRIG    = 5
    ECHO    = 18
    LED     = 2
    RELAY   = 4
    BUZZER  = 14
    SERVO   = 12
    I2C_SDA = 21
    I2C_SCL = 22


# ============================================================================
# Params - tuning de tempo, thresholds e portas
# ============================================================================
class Params:
    SENSOR_TICK_MS     = getattr(config, "READ_INTERVAL_MS", 2000)
    TELEMETRY_TICK_MS  = getattr(config, "MQTT_INTERVAL_MS", 5000)
    MQTT_RETRY_TICK_MS = getattr(config, "MQTT_RECONNECT_MS", 10000)
    MQTT_PING_TICK_MS  = 10000
    MQTT_KEEPALIVE_S   = 60
    MQTT_PROBE_TIMEOUT = getattr(config, "MQTT_CONNECT_TIMEOUT_S", 8)
    HTTP_PORT          = getattr(config, "HTTP_PORT", 80)
    DARK_LDR_CUTOFF    = getattr(config, "LDR_DARK_THRESHOLD", 1800)
    HOT_TEMP_CUTOFF_C  = getattr(config, "TEMP_RELAY_THRESHOLD_C", 28)
    AUTO_DEFAULT       = getattr(config, "AUTO_MODE_DEFAULT", True)
    LOOP_SLEEP_MS      = 25
    # Servo SG90 - duty MicroPython escala 0..1023 em 50 Hz
    SERVO_DUTY_BASE = 26
    SERVO_DUTY_SPAN = 102
    # HC-SR04 - microsegundos
    HCSR04_TRIG_US     = 10
    HCSR04_TIMEOUT_US  = 30000
    SPEED_OF_SOUND_DIV = 0.0343 / 2


# ----- Topicos MQTT (preservados do original) --------------------------------
TOPIC_PREFIX_DEFAULT = "casa"
LEGACY_CMD_TOPICS = ("casa/led", "casa/rele", "casa/buzzer", "casa/servo")


# ============================================================================
# Logging com bordas para secoes de boot, [TAG] para mensagens de rotina
# ============================================================================
_BORDER_W = 50


def log_section(tag, message):
    bar_top    = "=" * _BORDER_W
    title      = "== " + tag + " " + "=" * (_BORDER_W - len(tag) - 4)
    body       = "|| " + str(message)
    bar_bottom = "=" * _BORDER_W
    print("")
    print(title)
    print(body)
    print(bar_bottom)


def log(tag, *parts):
    line = "[" + tag + "]"
    for p in parts:
        line += " " + str(p)
    print(line)


def _truthy(v):
    return str(v).lower() in ("1", "true", "on", "ligar", "sim")


def _as_bytes(v):
    if isinstance(v, bytes):
        return v
    return str(v).encode()


# ============================================================================
# SensorHub - DHT22 + PIR + LDR + HC-SR04
# ============================================================================
class SensorHub:
    def __init__(self):
        self._dht = dht.DHT22(Pin(Pinout.DHT))
        self._pir = Pin(Pinout.PIR, Pin.IN)
        self._ldr = ADC(Pin(Pinout.LDR))
        self._ldr.atten(ADC.ATTN_11DB)
        self._trig = Pin(Pinout.TRIG, Pin.OUT)
        self._echo = Pin(Pinout.ECHO, Pin.IN)
        self.last_temp = None
        self.last_humidity = None
        self.last_motion = False
        self.last_light = 0
        self.last_distance_cm = None
        self.last_error = ""

    def _measure_distance(self):
        self._trig.off()
        time.sleep_us(2)
        self._trig.on()
        time.sleep_us(Params.HCSR04_TRIG_US)
        self._trig.off()
        try:
            dur = time_pulse_us(self._echo, 1, Params.HCSR04_TIMEOUT_US)
        except OSError:
            return None
        if dur < 0:
            return None
        return round(dur * Params.SPEED_OF_SOUND_DIV, 1)

    def poll(self):
        try:
            self._dht.measure()
            self.last_temp = self._dht.temperature()
            self.last_humidity = self._dht.humidity()
        except Exception as exc:
            self.last_error = "DHT22: " + str(exc)
            log("SensorHub", "ERRO", self.last_error)

        try:
            self.last_light = self._ldr.read()
        except Exception as exc:
            self.last_error = "LDR: " + str(exc)
            log("SensorHub", "ERRO", self.last_error)

        self.last_motion = bool(self._pir.value())
        self.last_distance_cm = self._measure_distance()
        return self.snapshot()

    def snapshot(self):
        return {
            "temp": self.last_temp,
            "humidity": self.last_humidity,
            "distance_cm": self.last_distance_cm,
            "light": self.last_light,
            "motion": self.last_motion,
        }


# ============================================================================
# ActuatorBank - LED + RELE + BUZZER + SERVO
# ============================================================================
class ActuatorBank:
    def __init__(self):
        self._led = Pin(Pinout.LED, Pin.OUT)
        self._relay = Pin(Pinout.RELAY, Pin.OUT)
        self._buzzer = Pin(Pinout.BUZZER, Pin.OUT)
        self._servo = PWM(Pin(Pinout.SERVO), freq=50)
        self.servo_angle = 90
        self.set_servo(self.servo_angle)

    def set_led(self, value):
        self._led.value(1 if _truthy(value) else 0)

    def set_relay(self, value):
        self._relay.value(1 if _truthy(value) else 0)

    def set_buzzer(self, value):
        self._buzzer.value(1 if _truthy(value) else 0)

    def set_servo(self, angle):
        try:
            a = int(angle)
        except Exception:
            a = 0
        if a < 0:
            a = 0
        elif a > 180:
            a = 180
        duty = int(Params.SERVO_DUTY_BASE + (a / 180) * Params.SERVO_DUTY_SPAN)
        self._servo.duty(duty)
        self.servo_angle = a

    def snapshot(self):
        return {
            "led": self._led.value(),
            "relay": self._relay.value(),
            "buzzer": self._buzzer.value(),
            "servo_angle": self.servo_angle,
        }


# ============================================================================
# DisplaySSD1306 - falha silenciosa
# ============================================================================
class DisplaySSD1306:
    def __init__(self):
        self._oled = None
        try:
            i2c = I2C(0, scl=Pin(Pinout.I2C_SCL), sda=Pin(Pinout.I2C_SDA))
            self._oled = SSD1306_I2C(128, 64, i2c)
            log("DisplaySSD1306", "iniciado em I2C0")
        except Exception as exc:
            log("DisplaySSD1306", "desabilitado:", exc)

    def render(self, sensors):
        if self._oled is None:
            return
        try:
            self._oled.fill(0)
            self._oled.text("Casa Residencial", 0, 0)
            self._oled.text("T: {}C U:{}%".format(sensors["temp"], sensors["humidity"]), 0, 12)
            d = sensors["distance_cm"]
            if d is None:
                self._oled.text("Dist: timeout", 0, 24)
            else:
                self._oled.text("Dist: {}cm".format(d), 0, 24)
            self._oled.text("Luz: {}".format(sensors["light"]), 0, 36)
            self._oled.text("Mov: {}".format("SIM" if sensors["motion"] else "NAO"), 0, 48)
            self._oled.show()
        except Exception as exc:
            log("DisplaySSD1306", "ERRO:", exc)


# ============================================================================
# AutoLogic - regras de automacao
# ============================================================================
class AutoLogic:
    def __init__(self, actuators, dark_cutoff, temp_cutoff_c):
        self._actuators = actuators
        self._dark_cutoff = dark_cutoff
        self._temp_cutoff_c = temp_cutoff_c
        self.enabled = Params.AUTO_DEFAULT

    def disable_for_manual(self):
        self.enabled = False

    def set_enabled(self, value):
        self.enabled = bool(_truthy(value)) if isinstance(value, str) else bool(value)

    def evaluate(self, sensors):
        if not self.enabled:
            return
        is_dark = sensors["light"] < self._dark_cutoff
        has_motion = bool(sensors["motion"])
        self._actuators.set_led(is_dark and has_motion)
        self._actuators.set_buzzer(is_dark and has_motion)
        t = sensors["temp"]
        self._actuators.set_relay(t is not None and t >= self._temp_cutoff_c)


# ============================================================================
# WiFiStation
# ============================================================================
class WiFiStation:
    def __init__(self):
        self._wlan = None
        self.ip = ""

    def connect(self, timeout_s=25):
        wlan = network.WLAN(network.STA_IF)
        wlan.active(True)
        if not wlan.isconnected():
            log("WiFiStation", "conectando em", config.WIFI_SSID)
            wlan.connect(config.WIFI_SSID, config.WIFI_PASSWORD)
            t0 = time.ticks_ms()
            while not wlan.isconnected():
                if time.ticks_diff(time.ticks_ms(), t0) > timeout_s * 1000:
                    log("WiFiStation", "ERRO timeout")
                    return None
                time.sleep_ms(300)
        self._wlan = wlan
        self.ip = wlan.ifconfig()[0]
        log("WiFiStation", "conectado:", self.ip)
        return wlan


# ============================================================================
# NetworkProbe - diagnostico de outbound (uma vez no boot)
# ============================================================================
class NetworkProbe:
    PROBES = (
        ("HTTP google",     "www.google.com",     80,   5),
        ("DNS Cloudflare",  "1.1.1.1",            53,   5),
        ("MQTT 1883",       "test.mosquitto.org", 1883, 5),
        ("MQTT 8883/TLS",   "test.mosquitto.org", 8883, 5),
    )

    @staticmethod
    def _tcp_probe(label, host, port, timeout_s):
        try:
            addr = socket.getaddrinfo(host, port)[0][-1]
        except Exception as exc:
            log("NetworkProbe", "{:18s} DNS FAIL: {}".format(label, exc))
            return False
        s = socket.socket()
        try:
            s.settimeout(timeout_s)
            s.connect(addr)
            log("NetworkProbe", "{:18s} TCP OK  -> {}:{}".format(label, host, port))
            return True
        except Exception as exc:
            log("NetworkProbe", "{:18s} TCP FAIL ({}:{}): {}".format(label, host, port, exc))
            return False
        finally:
            try:
                s.close()
            except Exception:
                pass

    def run_once(self):
        results = {}
        for label, host, port, timeout in self.PROBES:
            results[label] = self._tcp_probe(label, host, port, timeout)
        http_ok = results.get("HTTP google", False)
        dns_tcp_ok = results.get("DNS Cloudflare", False)
        mqtt_ok = results.get("MQTT 1883", False)
        mqtt_tls_ok = results.get("MQTT 8883/TLS", False)
        if not (http_ok or dns_tcp_ok):
            log("NetworkProbe", "OUTBOUND BLOQUEADO. Verifique gateway/firewall.")
        elif http_ok and not mqtt_ok and mqtt_tls_ok:
            log("NetworkProbe", "PORTA 1883 bloqueada, 8883 OK. Use MQTT_USE_TLS=True.")
        elif http_ok and not mqtt_ok and not mqtt_tls_ok:
            log("NetworkProbe", "1883 e 8883 BLOQUEADAS. Use broker local/host.wokwi.internal.")


# ============================================================================
# MqttClient - wrapper sobre umqtt.simple
# ============================================================================
class MqttClient:
    def __init__(self, automation, actuators, telemetry_provider):
        self._automation = automation
        self._actuators = actuators
        self._telemetry_provider = telemetry_provider
        self._client = None
        self._client_id_suffix = None
        self._prefix = getattr(config, "MQTT_TOPIC_PREFIX", TOPIC_PREFIX_DEFAULT)
        self._pub_topic = config.MQTT_TOPIC_PUB
        self.status = "offline"

    def _entropy_suffix(self):
        if self._client_id_suffix is None:
            try:
                e = os.urandom(3)
                self._client_id_suffix = "".join("{:02x}".format(b) for b in e)
            except Exception:
                self._client_id_suffix = str(time.ticks_ms() & 0xFFFFFF)
        return self._client_id_suffix

    def _build_client_id(self):
        return "{}_{}".format(config.MQTT_CLIENT_ID, self._entropy_suffix())

    def _subscribe_all(self, client):
        topics = (
            self._prefix + "/cmd/led",
            self._prefix + "/cmd/relay",
            self._prefix + "/cmd/rele",
            self._prefix + "/cmd/buzzer",
            self._prefix + "/cmd/servo",
            self._prefix + "/cmd/auto",
        )
        for t in topics:
            client.subscribe(_as_bytes(t))
        for t in LEGACY_CMD_TOPICS:
            client.subscribe(_as_bytes(t))

    def _tcp_probe(self, host, port, timeout_s):
        addr = socket.getaddrinfo(host, port)[0][-1]
        probe = socket.socket()
        try:
            probe.settimeout(timeout_s)
            probe.connect(addr)
        finally:
            try:
                probe.close()
            except Exception:
                pass

    def _on_command(self, topic_bytes, message_bytes):
        topic = topic_bytes.decode() if isinstance(topic_bytes, bytes) else str(topic_bytes)
        msg = message_bytes.decode().strip().lower() if isinstance(message_bytes, bytes) else str(message_bytes).strip().lower()
        log("MqttClient", "RX", topic, msg)
        cmd = topic.rsplit("/", 1)[-1]
        if cmd == "led":
            self._automation.disable_for_manual()
            self._actuators.set_led(msg)
        elif cmd == "relay" or cmd == "rele":
            self._automation.disable_for_manual()
            self._actuators.set_relay(msg)
        elif cmd == "buzzer":
            self._automation.disable_for_manual()
            self._actuators.set_buzzer(msg)
        elif cmd == "servo":
            self._actuators.set_servo(msg)
        elif cmd == "auto":
            self._automation.set_enabled(msg)

    def connect(self):
        use_tls = getattr(config, "MQTT_USE_TLS", False)
        port = getattr(config, "MQTT_PORT", 8883 if use_tls else 1883)
        brokers = getattr(config, "MQTT_BROKERS", (config.MQTT_BROKER,))
        client_id = self._build_client_id()
        last_error = None
        scheme = "mqtts" if use_tls else "mqtt"

        for broker in brokers:
            log("MqttClient", "tentando", scheme, broker + ":" + str(port), "client_id=" + client_id)
            try:
                self._tcp_probe(broker, port, Params.MQTT_PROBE_TIMEOUT)
                if use_tls:
                    for _ in range(3):
                        gc.collect()
                    log("MEM", "heap antes do TLS:", gc.mem_free())
                ssl_params = {"server_hostname": broker, "cert_reqs": 0} if use_tls else None
                user = getattr(config, "MQTT_USER", None)
                pswd = getattr(config, "MQTT_PASSWORD", None)
                client = UmqttClient(
                    client_id=_as_bytes(client_id),
                    server=broker,
                    port=port,
                    user=user,
                    password=pswd,
                    keepalive=Params.MQTT_KEEPALIVE_S,
                    ssl=use_tls,
                    ssl_params=ssl_params,
                )
                client.set_callback(self._on_command)
                client.connect()
                self._subscribe_all(client)
            except Exception as exc:
                last_error = "{} -> {}".format(broker, exc)
                log("MqttClient", "falhou:", exc)
                try:
                    client.disconnect()  # type: ignore[name-defined]
                except Exception:
                    pass
                continue

            self._client = client
            self.status = "online"
            config.MQTT_BROKER = broker
            log("MqttClient", "conectado em", broker)
            return True

        self.status = "offline"
        log("MqttClient", "ERRO indisponivel em todos os brokers:", last_error)
        return False

    def disconnect(self):
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self.status = "offline"

    def is_online(self):
        return self._client is not None

    def loop_once(self):
        if self._client is None:
            return
        try:
            self._client.check_msg()
        except OSError as exc:
            if exc.args and exc.args[0] == -1:
                return
            log("MqttClient", "ERRO ler:", exc)
            self.disconnect()
        except Exception as exc:
            log("MqttClient", "ERRO ler:", exc)
            self.disconnect()

    def publish_state(self):
        if self._client is None:
            return
        try:
            payload = json.dumps(self._telemetry_provider())
            self._client.publish(_as_bytes(self._pub_topic), _as_bytes(payload))
            log("MqttClient", "TX", self._pub_topic + ":", payload)
        except Exception as exc:
            log("MqttClient", "ERRO publish:", exc)
            self.disconnect()

    def ping(self):
        if self._client is None:
            return
        try:
            self._client.ping()
        except Exception:
            pass


# ============================================================================
# HttpFrontend - servidor HTTP + dashboard
# ============================================================================
class HttpFrontend:
    def __init__(self, port, actuators, automation, telemetry_provider):
        self._port = port
        self._actuators = actuators
        self._automation = automation
        self._telemetry_provider = telemetry_provider
        self._server = None

    def start(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            except Exception:
                pass
            s.bind(("0.0.0.0", self._port))
            s.listen(3)
            s.setblocking(False)
            self._server = s
            log("HttpFrontend", "pronto na porta", self._port)
            return True
        except Exception as exc:
            log("HttpFrontend", "ERRO bind:", exc)
            return False

    def _route(self, path):
        if path == "/led/on":
            self._automation.disable_for_manual()
            self._actuators.set_led("on")
        elif path == "/led/off":
            self._automation.disable_for_manual()
            self._actuators.set_led("off")
        elif path == "/rele/on":
            self._automation.disable_for_manual()
            self._actuators.set_relay("on")
        elif path == "/rele/off":
            self._automation.disable_for_manual()
            self._actuators.set_relay("off")
        elif path == "/buzzer/on":
            self._automation.disable_for_manual()
            self._actuators.set_buzzer("on")
        elif path == "/buzzer/off":
            self._automation.disable_for_manual()
            self._actuators.set_buzzer("off")
        elif path == "/auto/on":
            self._automation.set_enabled(True)
        elif path == "/auto/off":
            self._automation.set_enabled(False)
        elif path.startswith("/servo/"):
            self._actuators.set_servo(path.rsplit("/", 1)[-1])

    @staticmethod
    def _parse_path(request):
        try:
            return request.split("\r\n", 1)[0].split(" ")[1]
        except Exception:
            return "/"

    @staticmethod
    def _escape(value):
        return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _render_dashboard(self):
        d = self._telemetry_provider()
        dist_cm = d["distance_cm"]
        dist_text = "--" if dist_cm is None else "{} cm".format(dist_cm)
        # Barras: luminosidade 0..4095 (ADC ESP32); distancia 0..200 cm (alcance HC-SR04 util)
        light_pct = 0
        try:
            light_pct = max(0, min(100, int(d["light"] * 100 / 4095)))
        except Exception:
            light_pct = 0
        dist_pct = 0
        if dist_cm is not None:
            try:
                dist_pct = max(0, min(100, int(float(dist_cm) * 100 / 200)))
            except Exception:
                dist_pct = 0
        # Angulo do servo 0..180 -> percentual para gradiente do track
        servo_pct = max(0, min(100, int(d["servo_angle"] * 100 / 180)))

        return """<!doctype html>
<html lang="pt-br">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Casa Residencial</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;min-height:100vh;background:linear-gradient(135deg,#0f172a 0%,#1e1b4b 50%,#0f172a 100%);color:#e2e8f0;padding:20px 12px;line-height:1.4}}
.shell{{max-width:600px;margin:0 auto;display:flex;flex-direction:column;gap:18px}}
.hero{{padding:22px 24px;background:linear-gradient(120deg,rgba(99,102,241,0.25),rgba(168,85,247,0.15));border:1px solid rgba(255,255,255,0.1);border-radius:20px;backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);box-shadow:0 8px 32px rgba(0,0,0,0.3)}}
.hero h1{{font-size:1.6rem;font-weight:700;letter-spacing:-0.02em;background:linear-gradient(90deg,#a5b4fc,#f0abfc);-webkit-background-clip:text;background-clip:text;color:transparent}}
.hero .sub{{font-size:0.82rem;color:#94a3b8;margin-top:4px}}
.chips{{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}}
.chip{{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:99px;font-size:0.78rem;font-weight:500;border:1px solid rgba(255,255,255,0.12);background:rgba(255,255,255,0.04)}}
.dot{{width:8px;height:8px;border-radius:50%;display:inline-block}}
.dot.on{{background:#22c55e;box-shadow:0 0 0 0 rgba(34,197,94,0.7);animation:pulse 2s infinite}}
.dot.off{{background:#64748b}}
.dot.warn{{background:#f59e0b}}
@keyframes pulse{{0%{{box-shadow:0 0 0 0 rgba(34,197,94,0.6)}}70%{{box-shadow:0 0 0 10px rgba(34,197,94,0)}}100%{{box-shadow:0 0 0 0 rgba(34,197,94,0)}}}}
.panel{{padding:18px 20px;background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.08);border-radius:18px;backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);box-shadow:0 4px 24px rgba(0,0,0,0.2)}}
.panel h2{{font-size:0.75rem;text-transform:uppercase;letter-spacing:0.12em;color:#94a3b8;margin-bottom:14px;font-weight:600}}
.row{{display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-bottom:1px solid rgba(255,255,255,0.06)}}
.row:last-child{{border-bottom:none}}
.row .lbl{{font-size:0.9rem;color:#cbd5e1;display:flex;align-items:center;gap:9px}}
.row .lbl .ico{{font-size:1.15rem}}
.row .val{{font-size:1.05rem;font-weight:600;color:#f1f5f9;font-variant-numeric:tabular-nums}}
.bar{{margin-top:6px;height:6px;background:rgba(255,255,255,0.08);border-radius:99px;overflow:hidden}}
.bar > span{{display:block;height:100%;border-radius:99px;transition:width 0.4s ease}}
.bar .b-light{{background:linear-gradient(90deg,#1e293b,#fbbf24,#fef3c7)}}
.bar .b-dist{{background:linear-gradient(90deg,#06b6d4,#22d3ee)}}
.bar .b-servo{{background:linear-gradient(90deg,#8b5cf6,#ec4899)}}
.stack{{display:flex;flex-direction:column;gap:14px}}
.toggle{{display:grid;grid-template-columns:1fr 1fr;gap:6px;padding:4px;background:rgba(0,0,0,0.25);border-radius:12px;border:1px solid rgba(255,255,255,0.06)}}
.toggle a{{display:flex;align-items:center;justify-content:center;padding:10px;border-radius:9px;text-decoration:none;font-weight:600;font-size:0.85rem;color:#cbd5e1;transition:all 0.25s ease}}
.toggle a.on.active{{background:linear-gradient(135deg,#22c55e,#16a34a);color:#fff;box-shadow:0 4px 12px rgba(34,197,94,0.35)}}
.toggle a.off.active{{background:linear-gradient(135deg,#ef4444,#b91c1c);color:#fff;box-shadow:0 4px 12px rgba(239,68,68,0.35)}}
.toggle a:hover{{background:rgba(255,255,255,0.06);color:#fff}}
.toggle a.on.active:hover,.toggle a.off.active:hover{{filter:brightness(1.1)}}
.ctrl{{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:10px 0;border-bottom:1px solid rgba(255,255,255,0.06)}}
.ctrl:last-child{{border-bottom:none}}
.ctrl .lbl{{display:flex;align-items:center;gap:9px;font-size:0.92rem;color:#e2e8f0;flex:1}}
.ctrl .lbl .ico{{font-size:1.15rem}}
.ctrl .toggle{{flex:0 0 180px}}
.servo{{padding-top:14px}}
.servo .head{{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}}
.servo .head span{{font-size:1.05rem;font-weight:700;color:#f1f5f9}}
.servo input[type=range]{{-webkit-appearance:none;width:100%;height:8px;border-radius:99px;background:rgba(255,255,255,0.08);outline:none}}
.servo input[type=range]::-webkit-slider-thumb{{-webkit-appearance:none;appearance:none;width:22px;height:22px;border-radius:50%;background:linear-gradient(135deg,#8b5cf6,#ec4899);cursor:pointer;border:3px solid #0f172a;box-shadow:0 2px 8px rgba(139,92,246,0.5);transition:transform 0.15s}}
.servo input[type=range]::-webkit-slider-thumb:hover{{transform:scale(1.15)}}
.servo input[type=range]::-moz-range-thumb{{width:22px;height:22px;border-radius:50%;background:linear-gradient(135deg,#8b5cf6,#ec4899);cursor:pointer;border:3px solid #0f172a}}
.servo .quick{{display:flex;gap:6px;margin-top:10px}}
.servo .quick a{{flex:1;text-align:center;padding:7px;background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.08);border-radius:8px;color:#cbd5e1;text-decoration:none;font-size:0.82rem;font-weight:500;transition:all 0.2s}}
.servo .quick a:hover{{background:rgba(139,92,246,0.2);color:#fff;border-color:rgba(139,92,246,0.4)}}
.foot{{font-size:0.75rem;color:#64748b;text-align:center;padding:8px}}
.foot code{{background:rgba(255,255,255,0.06);padding:2px 6px;border-radius:4px;color:#a5b4fc}}
.err{{margin-top:8px;padding:8px 12px;background:rgba(239,68,68,0.08);border:1px solid rgba(239,68,68,0.2);border-radius:9px;font-size:0.78rem;color:#fca5a5}}
</style>
</head>
<body>
<div class="shell">

  <div class="hero">
    <h1>Casa Residencial</h1>
    <div class="sub">Painel de controle IoT &middot; ESP32 + MicroPython</div>
    <div class="chips">
      <span class="chip"><span class="dot {mqtt_class}"></span>MQTT {mqtt}</span>
      <span class="chip"><span class="dot {wifi_class}"></span>WiFi <code>{wifi_ip}</code></span>
      <span class="chip"><span class="dot {auto_class}"></span>Auto {auto}</span>
    </div>
  </div>

  <div class="panel">
    <h2>Sensores</h2>
    <div class="row"><div class="lbl"><span class="ico">&#x1F321;</span>Temperatura</div><div class="val">{temp} &deg;C</div></div>
    <div class="row"><div class="lbl"><span class="ico">&#x1F4A7;</span>Umidade</div><div class="val">{humidity}%</div></div>
    <div class="row">
      <div style="flex:1">
        <div class="lbl" style="justify-content:space-between;display:flex"><span><span class="ico">&#x2600;</span> Luminosidade</span><span class="val">{light}</span></div>
        <div class="bar"><span class="b-light" style="width:{light_pct}%"></span></div>
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <div class="lbl" style="justify-content:space-between;display:flex"><span><span class="ico">&#x1F4CF;</span> Distancia</span><span class="val">{distance}</span></div>
        <div class="bar"><span class="b-dist" style="width:{dist_pct}%"></span></div>
      </div>
    </div>
    <div class="row"><div class="lbl"><span class="ico">&#x1F6B6;</span>Movimento</div><div class="val"><span class="dot {motion_class}" style="margin-right:6px"></span>{motion}</div></div>
  </div>

  <div class="panel">
    <h2>Estado dos atuadores</h2>
    <div class="row"><div class="lbl"><span class="ico">&#x1F4A1;</span>LED</div><div class="val">{led_text}</div></div>
    <div class="row"><div class="lbl"><span class="ico">&#x26A1;</span>Rele</div><div class="val">{relay_text}</div></div>
    <div class="row"><div class="lbl"><span class="ico">&#x1F50A;</span>Buzzer</div><div class="val">{buzzer_text}</div></div>
    <div class="row"><div class="lbl"><span class="ico">&#x1F39B;</span>Servo</div><div class="val">{servo_angle}&deg;</div></div>
  </div>

  <div class="panel">
    <h2>Controles</h2>
    <div class="ctrl">
      <div class="lbl"><span class="ico">&#x1F4A1;</span>LED</div>
      <div class="toggle"><a class="on {led_on_active}" href="/led/on">ON</a><a class="off {led_off_active}" href="/led/off">OFF</a></div>
    </div>
    <div class="ctrl">
      <div class="lbl"><span class="ico">&#x26A1;</span>Rele</div>
      <div class="toggle"><a class="on {relay_on_active}" href="/rele/on">ON</a><a class="off {relay_off_active}" href="/rele/off">OFF</a></div>
    </div>
    <div class="ctrl">
      <div class="lbl"><span class="ico">&#x1F50A;</span>Buzzer</div>
      <div class="toggle"><a class="on {buzzer_on_active}" href="/buzzer/on">ON</a><a class="off {buzzer_off_active}" href="/buzzer/off">OFF</a></div>
    </div>
    <div class="ctrl">
      <div class="lbl"><span class="ico">&#x1F916;</span>Modo automatico</div>
      <div class="toggle"><a class="on {auto_on_active}" href="/auto/on">ON</a><a class="off {auto_off_active}" href="/auto/off">OFF</a></div>
    </div>
  </div>

  <div class="panel servo">
    <h2>Servo motor</h2>
    <div class="head"><div class="lbl"><span class="ico">&#x1F39B;</span> Angulo</div><span>{servo_angle}&deg;</span></div>
    <input id="srv" type="range" min="0" max="180" value="{servo_angle}" oninput="document.getElementById('srvval').textContent=this.value+'&deg;'" onchange="location.href='/servo/'+this.value">
    <div style="text-align:right;margin-top:4px;color:#94a3b8;font-size:0.8rem"><span id="srvval">{servo_angle}&deg;</span></div>
    <div class="quick">
      <a href="/servo/0">0&deg;</a>
      <a href="/servo/45">45&deg;</a>
      <a href="/servo/90">90&deg;</a>
      <a href="/servo/135">135&deg;</a>
      <a href="/servo/180">180&deg;</a>
    </div>
  </div>

  {err_block}

  <div class="foot">
    Uptime: {uptime_ms} ms &middot; API: <code>/api/status</code>
  </div>

</div>
</body>
</html>""".format(
            wifi_ip=self._escape(d["wifi_ip"]) if d["wifi_ip"] else "--",
            wifi_class="on" if d["wifi_ip"] else "off",
            mqtt=self._escape(d["mqtt"]),
            mqtt_class="on" if d["mqtt"] == "online" else "off",
            auto="ON" if d["auto_mode"] else "OFF",
            auto_class="on" if d["auto_mode"] else "off",
            temp=self._escape(d["temp"]) if d["temp"] is not None else "--",
            humidity=self._escape(d["humidity"]) if d["humidity"] is not None else "--",
            distance=self._escape(dist_text),
            dist_pct=dist_pct,
            light=self._escape(d["light"]),
            light_pct=light_pct,
            motion="DETECTADO" if d["motion"] else "Parado",
            motion_class="on" if d["motion"] else "off",
            servo_angle=self._escape(d["servo_angle"]),
            servo_pct=servo_pct,
            led_text="Ligado" if d["led"] else "Desligado",
            relay_text="Ligado" if d["relay"] else "Desligado",
            buzzer_text="Ligado" if d["buzzer"] else "Desligado",
            led_on_active="active" if d["led"] else "",
            led_off_active="active" if not d["led"] else "",
            relay_on_active="active" if d["relay"] else "",
            relay_off_active="active" if not d["relay"] else "",
            buzzer_on_active="active" if d["buzzer"] else "",
            buzzer_off_active="active" if not d["buzzer"] else "",
            auto_on_active="active" if d["auto_mode"] else "",
            auto_off_active="active" if not d["auto_mode"] else "",
            uptime_ms=d["uptime_ms"],
            err_block=('<div class="err">Ultimo erro: ' + self._escape(d["last_error"]) + '</div>') if d["last_error"] else "",
        )

    @staticmethod
    def _respond(conn, body, content_type="text/html; charset=utf-8", status="200 OK"):
        body_bytes = body.encode() if isinstance(body, str) else body
        headers = (
            "HTTP/1.1 {}\r\n"
            "Content-Type: {}\r\n"
            "Content-Length: {}\r\n"
            "Connection: close\r\n\r\n"
        ).format(status, content_type, len(body_bytes))
        conn.send(headers.encode())
        conn.send(body_bytes)

    def poll(self):
        if self._server is None:
            return
        try:
            conn, addr = self._server.accept()
        except OSError:
            return
        try:
            try:
                conn.settimeout(2)
            except Exception:
                pass
            request = conn.recv(1024).decode()
            path = self._parse_path(request)
            self._route(path)
            if path == "/api/status":
                self._respond(conn, json.dumps(self._telemetry_provider()), "application/json; charset=utf-8")
            else:
                self._respond(conn, self._render_dashboard())
            log("HttpFrontend", addr, path)
        except Exception as exc:
            log("HttpFrontend", "ERRO:", exc)
        finally:
            try:
                conn.close()
            except Exception:
                pass


# ============================================================================
# AppCore - orquestrador
# ============================================================================
class AppCore:
    def __init__(self):
        self.last_error = ""
        # Hardware instanciado preguicosamente em startup() para respeitar
        # a ordem de boot: WiFi -> sensores -> atuadores -> display -> diag -> automation -> MQTT -> HTTP
        self.wifi = None
        self.sensors = None
        self.actuators = None
        self.display = None
        self.probe = None
        self.automation = None
        self.mqtt = None
        self.http = None

    def _set_error(self, msg):
        self.last_error = str(msg)
        log("ERR", self.last_error)

    def telemetry(self):
        s = self.sensors.snapshot() if self.sensors else {"temp": None, "humidity": None, "distance_cm": None, "light": 0, "motion": False}
        a = self.actuators.snapshot() if self.actuators else {"led": 0, "relay": 0, "buzzer": 0, "servo_angle": 90}
        return {
            "temp": s["temp"],
            "humidity": s["humidity"],
            "distance_cm": s["distance_cm"],
            "light": s["light"],
            "motion": s["motion"],
            "led": a["led"],
            "relay": a["relay"],
            "buzzer": a["buzzer"],
            "servo_angle": a["servo_angle"],
            "auto_mode": self.automation.enabled if self.automation else Params.AUTO_DEFAULT,
            "wifi_ip": self.wifi.ip if self.wifi else "",
            "mqtt": self.mqtt.status if self.mqtt else "offline",
            "uptime_ms": time.ticks_ms(),
            "last_error": self.last_error,
        }

    def startup(self):
        log_section("BOOT", "Iniciando Casa Residencial")

        # 1. WiFi primeiro
        log_section("WIFI", "Conectando rede sem fio")
        self.wifi = WiFiStation()
        wlan = self.wifi.connect()
        if wlan is None:
            self._set_error("Timeout conectando ao WiFi")
            return False

        # 2. Sensores
        log_section("SENSORS", "Inicializando barramento de sensores")
        self.sensors = SensorHub()
        self.sensors.poll()

        # 3. Atuadores
        log_section("ACTUATORS", "Inicializando atuadores")
        self.actuators = ActuatorBank()

        # 4. Display
        log_section("DISPLAY", "Inicializando OLED I2C")
        self.display = DisplaySSD1306()

        # 5. Diagnostico de rede (DEPOIS dos sensores/atuadores nesta versao)
        log_section("DIAG", "Probe de outbound TCP")
        self.probe = NetworkProbe()
        self.probe.run_once()

        # 6. Automacao
        log_section("AUTO", "Carregando regras de automacao")
        self.automation = AutoLogic(self.actuators, Params.DARK_LDR_CUTOFF, Params.HOT_TEMP_CUTOFF_C)

        # 7. MQTT
        log_section("MQTT", "Conectando broker MQTT")
        gc.collect()
        log("MEM", "heap antes do MQTT:", gc.mem_free())
        self.mqtt = MqttClient(self.automation, self.actuators, self.telemetry)
        self.mqtt.connect()

        # 8. HTTP
        log_section("HTTP", "Subindo servidor HTTP")
        self.http = HttpFrontend(Params.HTTP_PORT, self.actuators, self.automation, self.telemetry)
        self.http.start()

        log_section("READY", "Loop principal ativo")
        return True

    def run_forever(self):
        if not self.startup():
            log("BOOT", "ABORT - sem WiFi")
            return

        t_sensor = time.ticks_ms() - Params.SENSOR_TICK_MS
        t_telem  = time.ticks_ms() - Params.TELEMETRY_TICK_MS
        t_retry  = time.ticks_ms()
        t_ping   = time.ticks_ms()

        while True:
            self.http.poll()

            if time.ticks_diff(time.ticks_ms(), t_sensor) >= Params.SENSOR_TICK_MS:
                snap = self.sensors.poll()
                self.automation.evaluate(snap)
                self.display.render(snap)
                log("STATUS", self.telemetry())
                t_sensor = time.ticks_ms()

            self.mqtt.loop_once()

            if self.mqtt.is_online() and time.ticks_diff(time.ticks_ms(), t_ping) >= Params.MQTT_PING_TICK_MS:
                self.mqtt.ping()
                t_ping = time.ticks_ms()

            if (not self.mqtt.is_online()) and time.ticks_diff(time.ticks_ms(), t_retry) >= Params.MQTT_RETRY_TICK_MS:
                self.mqtt.connect()
                t_retry = time.ticks_ms()
                t_ping = time.ticks_ms()

            if self.mqtt.is_online() and time.ticks_diff(time.ticks_ms(), t_telem) >= Params.TELEMETRY_TICK_MS:
                self.mqtt.publish_state()
                t_telem = time.ticks_ms()

            time.sleep_ms(Params.LOOP_SLEEP_MS)


# ============================================================================
# Entry point
# ============================================================================
try:
    AppCore().run_forever()
except KeyboardInterrupt:
    log("BOOT", "interrompido pelo usuario")
except Exception as exc:
    log("ERR", "Falha fatal:", exc)
    raise
