# Configuracoes do projeto Casa Residencial.
# Wokwi usa esta rede padrao para liberar WiFi no ESP32 simulado.

WIFI_SSID = "Wokwi-GUEST"
WIFI_PASSWORD = ""

# Broker MQTT privado HiveMQ Cloud (TLS 8883, autenticacao obrigatoria).
MQTT_BROKER = "host.wokwi.internal"
MQTT_PORT = 1883
MQTT_USE_TLS = False

MQTT_CONNECT_TIMEOUT_S = 8

# Credenciais do broker privado.
MQTT_USER = ""
MQTT_PASSWORD = ""
MQTT_BROKERS = ("host.wokwi.internal",)

MQTT_TOPIC_PREFIX = "casa"
MQTT_TOPIC_PUB = "casa/data"
# Client ID fixo para teste. Para voltar a randomizar, use um prefixo
# como "esp32_smart_home_m2" e a funcao unique_client_id() em main.py
# adicionara sufixo aleatorio automaticamente.
MQTT_CLIENT_ID = "esp32_wokwi"

HTTP_PORT = 80

READ_INTERVAL_MS = 2000
MQTT_INTERVAL_MS = 5000
MQTT_RECONNECT_MS = 10000

# Ajuste conforme a leitura do LDR no simulador.
# No dashboard, observe "Luminosidade" e ajuste o limite se necessario.
LDR_DARK_THRESHOLD = 1800

# Rele liga automaticamente quando a temperatura chegar neste limite.
TEMP_RELAY_THRESHOLD_C = 28

AUTO_MODE_DEFAULT = True
