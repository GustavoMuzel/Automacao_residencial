# Casa Residencial - Wokwi + MicroPython + VS Code

Este pacote roda no Wokwi for VS Code com ESP32 (MicroPython v1.25.0), usando **Mosquitto local** como broker MQTT e **Node-RED local** servindo o FlowFuse Dashboard 2.0 — tudo no mesmo PC, sem nenhuma dependencia de servico em nuvem.

## Arquitetura final

```
+-----------------------+         +-----------------+         +---------------------+
| ESP32 simulado        |  MQTT   |   Mosquitto     |  MQTT   |  Node-RED LOCAL     |
| (Wokwi VS Code)       |<------->| local:1883      |<------->| (FlowFuse Dashboard |
| host.wokwi.internal   | porta   |                 |         |  2.0 em :1880)      |
+-----------------------+ 1883    +-----------------+         +---------------------+
                                                                     |
                                                                     v
                                                          http://localhost:1880/dashboard
```

### Por que esta arquitetura

Quatro descobertas obrigaram este desenho:

| Camada | Problema | Resolucao |
|--------|----------|-----------|
| ISP / firewall | Outbound porta 1883 bloqueada em redes residenciais | Broker local em vez de publico |
| Firmware MicroPython v1.25.0 (ESP-IDF 5.x) | Sem TLS (porta 1883 plain) evita o bug `MBEDTLS_ERR_MPI_ALLOC_FAILED` do handshake RSA em firmwares mais novos | Sem TLS (porta 1883 plain) |
| Wokwi VS Code Gateway | Gateway interno da extensao resolve `host.wokwi.internal` | Sem dependencia externa |
| FlowFuse Cloud (SaaS) | Nao alcanca `localhost` do usuario | Node-RED rodando local no mesmo PC |

Resultado: **zero rede externa, zero TLS, zero autenticacao** — todo o trafego fica dentro do PC.

## Arquivos importantes

```text
main.py                              Codigo MicroPython principal (arquitetura por classes)
config.py                            WiFi, MQTT, HTTP, automacao
boot.py                              Mensagem de boot
ssd1306.py                           Driver OLED
umqtt/simple.py                      Cliente MQTT corrigido (CONNECT, SUBSCRIBE, TLS)
wokwi.toml                           Configuracao Wokwi VS Code (gateway + port forward)
flows.json                           Fluxo Node-RED Dashboard 2.0 + GSheets + e-mail
diagram.json                         Circuito ESP32 + perifericos do Wokwi
esp32-firmware.bin                   Firmware MicroPython v1.25.0 (ESP32_GENERIC, ~1.7 MB)
tools/upload_wokwi_micropython.py    Uploader principal
tools/upload_serial_repl.py          Uploader via REPL amigavel/RFC2217
tools/diagnose_wokwi.py              Diagnostico rapido
upload.ps1                           Atalho PowerShell
upload.cmd                           Atalho CMD
requirements-dev.txt                 Dependencias locais
```

### Arquitetura interna do `main.py`

O `main.py` foi reorganizado em classes para separar responsabilidades. As funcionalidades externas (endpoints HTTP, topicos MQTT, dashboard, modo automatico) estao preservadas byte-a-byte; mudou apenas a organizacao interna.

As constantes de pinout viram a classe `Pinout` (`Pinout.LED`, `Pinout.DHT`, ...). As constantes de tempo, thresholds e portas viram a classe `Params` (`Params.SENSOR_TICK_MS`, `Params.DARK_LDR_CUTOFF`, ...).

| Classe            | Responsabilidade                                                   |
|-------------------|--------------------------------------------------------------------|
| `Pinout`          | Mapeamento estatico GPIO -> periferico.                            |
| `Params`          | Tuning: ticks, thresholds, portas, escalas de servo/HC-SR04.       |
| `SensorHub`       | DHT22, PIR, LDR (ADC), HC-SR04. Expoe `poll()` e `snapshot()`.     |
| `ActuatorBank`    | LED, rele, buzzer, servo PWM. Setters tipados por nome.            |
| `DisplaySSD1306`  | SSD1306 via I2C. Falha silenciosa se nao houver display.           |
| `AutoLogic`       | Regras: escuro+movimento liga LED/buzzer; temp >= cutoff liga rele.|
| `WiFiStation`     | Conexao STA com timeout.                                           |
| `NetworkProbe`    | Probe TCP de outbound (HTTP/DNS/MQTT) uma vez no boot.             |
| `MqttClient`      | Conexao MQTT (wrapper sobre `umqtt.simple.MQTTClient`/UmqttClient).|
| `HttpFrontend`    | HTTP listener, roteamento, dashboard, `/api/status`.               |
| `AppCore`         | Orquestrador: instancia tudo, monta telemetria, loop principal.    |

Ordem de inicializacao (v3): **WiFi -> sensores -> atuadores -> display -> diagnostico de rede -> automacao -> MQTT -> HTTP**.

Logs em dois formatos:
- **Secoes de boot** com bordas: `== BOOT ===...===` / `|| mensagem` / `===...===`.
- **Mensagens de rotina** com prefixo do nome da classe: `[SensorHub]`, `[ActuatorBank]`, `[MqttClient]`, `[HttpFrontend]`, `[WiFiStation]`, `[NetworkProbe]`, `[DisplaySSD1306]`, `[MEM]`, `[STATUS]`, `[ERR]`.

---

## Parte 1 — Pre-requisitos (instalar uma vez)

### 1.1 VS Code + Extensao Wokwi

- Baixe o VS Code: https://code.visualstudio.com/
- No VS Code, instale a extensao **Wokwi Simulator** (busque por "Wokwi" no Marketplace).
- Aceite a licenca free do Wokwi quando solicitado (`F1` -> `Wokwi: Request a new License`).

### 1.2 Python 3.10+

- Baixe e instale: https://www.python.org/downloads/
- Marque "Add Python to PATH" no instalador.
- Verifique:

```powershell
python --version
pip --version
```

### 1.3 Mosquitto para Windows

- Baixe e instale: https://mosquitto.org/download/
- O instalador cria um servico Windows por padrao. **Pare e desabilite esse servico** (vamos rodar Mosquitto manualmente em um terminal dedicado para enxergar os logs):

```powershell
# PowerShell como Administrador:
Stop-Service mosquitto -Force
Set-Service mosquitto -StartupType Manual
```

### 1.4 Arquivo de configuracao do Mosquitto

Crie o arquivo `%USERPROFILE%\mosquitto_wokwi.conf` com este conteudo exato:

```
listener 1883 0.0.0.0
allow_anonymous true
```

`0.0.0.0` e **essencial** para que o broker aceite conexoes vindas do simulador atraves do gateway interno do Wokwi VS Code (resolvido em `host.wokwi.internal` a partir do ESP32).

### 1.5 Node.js LTS + Node-RED

Node-RED roda em Node.js. Instale o Node.js LTS:
- Baixe: https://nodejs.org/ (versao **LTS**, atualmente 22.x ou superior)
- Verifique:

```powershell
node --version
npm --version
```

Instale Node-RED globalmente:

```powershell
npm install -g --unsafe-perm node-red
```

Confirme:

```powershell
node-red --version
```

### 1.6 Palettes do Node-RED para o Projeto M2

O `flows.json` usa nodes do FlowFuse Dashboard 2.0, Google Sheets e e-mail. Instale **antes** de importar o flow:

```powershell
cd "$env:USERPROFILE\.node-red"
if (-not (Test-Path package.json)) { npm init -y }
npm install --save `
  @flowfuse/node-red-dashboard `
  node-red-contrib-google-sheets `
  node-red-node-email
```

Aguarde "added N packages" no final.

### 1.7 Dependencias Python do projeto

No terminal do VS Code, na raiz do projeto:

```powershell
python -m pip install -r requirements-dev.txt
```

---

## Parte 2 — Fluxo de execucao (ordem obrigatoria)

Voce vai abrir **4 terminais PowerShell** no VS Code (Terminal -> Split). Cada um mantem um processo vivo.

### Terminal 1 — Mosquitto

```powershell
cd "C:\Program Files\mosquitto"
.\mosquitto -v -c "$env:USERPROFILE\mosquitto_wokwi.conf"
```

Aguarde:
```
mosquitto version 2.x.x running
Opening ipv4 listen socket on port 1883.
```

Deixe este terminal aberto.

> **Gateway:** a extensao Wokwi for VS Code embute um gateway interno que resolve `host.wokwi.internal` automaticamente. O `wokwi.toml` deste projeto nao contem chave `[net] gateway`.

### Terminal 2 — Node-RED

```powershell
node-red --userDir "$env:USERPROFILE\.node-red"
```

Aguarde:
```
[info] Server now running at http://127.0.0.1:1880/
```

Deixe este terminal aberto.

### Terminal 3 — Simulador Wokwi + upload

1. Abra `diagram.json` no VS Code.
2. `Ctrl+Shift+P` -> `Wokwi: Start Simulator`.
3. **Mantenha a aba do simulador visivel** (Wokwi VS Code pausa em background).
4. Faca upload do codigo:

```powershell
powershell -ExecutionPolicy Bypass -File .\upload.ps1
```

Saida esperada no Serial Monitor (logs com bordas para secoes de boot):
```
== BOOT ===========================================
|| Iniciando Casa Residencial
===================================================

== WIFI ===========================================
|| Conectando rede sem fio
===================================================
[WiFiStation] conectando em Wokwi-GUEST
[WiFiStation] conectado: 10.13.37.3

== SENSORS ========================================
|| Inicializando barramento de sensores
===================================================

== ACTUATORS ======================================
...

== DIAG ===========================================
|| Probe de outbound TCP
===================================================
[NetworkProbe] HTTP google        TCP OK
...

== MQTT ===========================================
|| Conectando broker MQTT
===================================================
[MqttClient] tentando mqtt host.wokwi.internal:1883 client_id=esp32_wokwi_<hex>
[MqttClient] conectado em host.wokwi.internal
[MqttClient] TX casa/data: {"temp": 24.0, ...}
```

---

## Parte 3 — Configurar o Node-RED (uma vez)

### 3.1 Acessar o editor

Abra no navegador:
```
http://localhost:1880
```

Voce ve o editor vazio (canvas em branco).

### 3.2 Importar o flow — UMA VEZ APENAS

**Atencao**: Cada `Import` no Node-RED **adiciona** ao workspace em vez de substituir. Se voce importar 3 vezes vai ter 3 paginas `Casa` duplicadas (warning `multiple pages configured with the same URL`).

1. Menu hamburger (≡, canto superior direito) -> **Import**.
2. **Select a file to import** -> escolha:
   ```
   E:\Projetos\automacao-residencial-m2-vscode\flows.json
   ```
3. Confirme que a opcao **Import to** esta em **current flow** (ou **new flow**) — **nunca repita** depois.
4. Clique em **Import**.

### 3.3 Deploy

Clique no botao vermelho **Deploy** (canto superior direito).

Imediatamente voce deve ver:

- Bolinha verde abaixo dos nos `MQTT IN - casa/data` e `MQTT OUT - comandos ESP32` com texto **connected**.
- No Terminal 1 (Mosquitto):
  ```
  New client connected from 127.0.0.1:XXXXX as flowfuse_m2 (p4, c1, k60).
  Sending CONNACK to flowfuse_m2 (0, 0)
  Received SUBSCRIBE from flowfuse_m2
  Received PUBLISH from esp32_wokwi_XXXXXX ('casa/data', ...)
  ```

### 3.4 Abrir o Dashboard 2.0

```
http://localhost:1880/dashboard
```

Voce ve:
- Grupo **Monitoramento**: gauges Temperatura / Umidade, chart Luminosidade, indicador Movimento, textos IP/MQTT/Uptime/Erro.
- Grupo **Controles**: botoes LED ON/OFF, Rele ON/OFF, Buzzer ON/OFF, slider Servo (0..180), switch Modo Automatico.

Clique em qualquer botao — em segundos voce ve no Serial Monitor `MQTT RX: casa/cmd/led on` e o atuador correspondente reagindo no Wokwi.

---

## Parte 4 — Como verificar que tudo esta saudavel

| Lugar | O que voce deve ver |
|-------|---------------------|
| Serial Monitor do Wokwi | `MQTT conectado em host.wokwi.internal` e linhas `MQTT TX casa/data: {...}` a cada 5 s |
| Terminal 1 (Mosquitto) | `Sending CONNACK`, `Received SUBSCRIBE`, `Received PUBLISH` repetindo |
| Terminal 2 (Node-RED) | `Server now running at http://127.0.0.1:1880/` + linhas `Added node: @flowfuse/node-red-dashboard:ui-*` no startup |
| Dashboard Node-RED | `http://localhost:1880/dashboard` — gauges animando |
| Dashboard HTTP simples | `http://localhost:8180` — pagina HTML servida diretamente do ESP32 |

---

## Pinagem (ESP32 DevKit C v4)

| Periferico | Pino | Notas |
|------------|------|-------|
| DHT22 (temperatura/umidade) | GPIO 15 | sinal digital |
| PIR (movimento) | GPIO 13 | sinal digital |
| LDR (luminosidade) | GPIO 34 | ADC (ATTN_11DB) |
| HC-SR04 TRIG | GPIO 5  | trigger |
| HC-SR04 ECHO | GPIO 18 | echo |
| LED | GPIO 2 | saida |
| Rele | GPIO 4 | saida |
| Buzzer | GPIO 14 | saida |
| Servo SG90 | GPIO 12 | PWM 50 Hz |
| OLED SSD1306 SDA | GPIO 21 | I2C |
| OLED SSD1306 SCL | GPIO 22 | I2C |

## Topicos MQTT

```
casa/data            telemetria JSON (ESP32 -> broker -> Node-RED)
casa/cmd/led         on | off
casa/cmd/relay       on | off
casa/cmd/rele        alias de casa/cmd/relay
casa/cmd/buzzer      on | off
casa/cmd/servo       0..180 (graus)
casa/cmd/auto        on | off (modo automatico)
```

Payloads aceitos por comandos booleanos: `on`, `off`, `true`, `false`, `1`, `0`, `ligar`.

Payload publicado em `casa/data` (todos os campos):
```json
{
  "temp": 24.0, "humidity": 40.0, "distance_cm": 123.4,
  "light": 1001, "motion": false,
  "led": 0, "relay": 0, "buzzer": 0, "servo_angle": 90,
  "auto_mode": true,
  "wifi_ip": "10.13.37.3", "mqtt": "online",
  "uptime_ms": 123456, "last_error": ""
}
```

---

## Parte 5 — Troubleshooting

### Node-RED: `Tipos nao reconhecidos importados: ui-theme, ui-base, ui-page, ...`

Os 3 palettes (`@flowfuse/node-red-dashboard`, `node-red-contrib-google-sheets`, `node-red-node-email`) nao estao instalados ou Node-RED nao foi reiniciado depois do `npm install`.

**Fix**: pare Node-RED (`Ctrl+C` no Terminal 3), rode o bloco da secao 1.6, e suba de novo com `node-red --userDir "$env:USERPROFILE\.node-red"`. Hard refresh do browser (`Ctrl+Shift+R`).

### Node-RED: `multiple pages configured with the same URL`

Voce importou o `flows.json` mais de uma vez — cada import duplica tudo.

**Fix cirurgico** (preserva config):
- Editor Node-RED -> hamburger (≡) -> **Configuration nodes** sidebar.
- Filtrar por `ui-page` — voce ve 2+ entradas `Casa`.
- Mantenha so a primeira (ID `ui_page_casa`); delete as outras.
- Repita para `ui-group`, `ui-base`, `ui-theme` e widgets duplicados.
- **Deploy**.

**Fix nuclear** (mais rapido se ainda nao customizou nada):
```powershell
# Parar Node-RED (Ctrl+C no Terminal 3)
$nrFlows = "$env:USERPROFILE\.node-red\flows.json"
Move-Item $nrFlows "$nrFlows.old" -Force
node-red --userDir "$env:USERPROFILE\.node-red"
# Importar flows.json UMA VEZ apenas, Deploy
```

### Node-RED: mqtt-in fica `connecting` em loop infinito

Voce esta usando **FlowFuse Cloud** (SaaS). Ela nao alcanca `localhost:1883` do seu PC.

**Fix**: use Node-RED local conforme Parte 1.5 + 1.6. Node-RED roda no mesmo PC que o Mosquitto e tudo se conecta via `localhost`.

### Serial Monitor: `MQTT indisponivel ... ETIMEDOUT (host.wokwi.internal)`

A extensao Wokwi for VS Code nao esta resolvendo `host.wokwi.internal`. Verifique:
- A extensao Wokwi esta atualizada (versao mais recente do Marketplace).
- A aba do simulador esta visivel e ativa (Wokwi pausa em background).
- `wokwi.toml` NAO contem a chave legada `[net] gateway = "ws://localhost:9011"` — ela conflita com o gateway interno da extensao.

### Serial Monitor: `MQTT indisponivel ... ECONNREFUSED`

Mosquitto nao esta rodando OU esta escutando so em `127.0.0.1`.
- Confirme Terminal 1 ativo.
- Confira `listener 1883 0.0.0.0` em `mosquitto_wokwi.conf`.

### Mosquitto: `Address already in use` ao iniciar

Servico Windows do Mosquitto ainda esta ativo. Pare com:
```powershell
Stop-Service mosquitto -Force
Set-Service mosquitto -StartupType Manual
```
Depois retome o Terminal 1.

### Wokwi: simulador pausa quando voce muda de aba

Comportamento esperado do Wokwi VS Code — o simulador so roda quando sua aba esta visivel. Mantenha a aba do simulador focada durante testes longos, ou divida a janela.

### Serial Monitor: `MBEDTLS_ERR_MPI_ALLOC_FAILED`

Voce ativou TLS (`MQTT_USE_TLS = True` em `config.py`). Firmwares ESP32 v1.26+ tem bug no handshake TLS RSA. Mantenha `MQTT_USE_TLS = False` e use a arquitetura Mosquitto local. O firmware deste projeto foi fixado em v1.25.0 para evitar a regressao do `machine.py` congelado a partir da v1.26.

### Dashboard 2.0: `N nodes are not configured correctly`

Verifique a versao instalada do pacote:
```powershell
cd "$env:USERPROFILE\.node-red"
npm list @flowfuse/node-red-dashboard
```
Deve ser `1.30.x` ou superior. Se for menor, atualize:
```powershell
npm install @flowfuse/node-red-dashboard@latest
```
E reinicie o Node-RED.

### `mpremote ... could not enter raw repl`

Use o uploader incluido (que usa REPL amigavel via RFC2217):
```powershell
powershell -ExecutionPolicy Bypass -File .\upload.ps1
```

### Upload travado ou perdendo bytes

Force modo lento (chunk pequeno via `exec(...)`):
```powershell
python tools/upload_wokwi_micropython.py --method exec --chunk-size 192
```

---

## Parte 6 — Configurar alertas (opcional)

Os alertas de **motion=true** e **distance<10 cm** estao prontos no fluxo mas precisam de credenciais Google Sheets e/ou Gmail para funcionar.

### 6.1 Google Sheets

1. Google Cloud Console -> criar projeto -> ativar **Google Sheets API**.
2. Criar **Service Account** -> baixar **chave JSON**.
3. Criar/abrir uma planilha e compartilhar com o `client_email` da Service Account (permissao Editor).
4. No Node-RED, abra o config node `gauth` -> cole o conteudo completo do JSON.
5. No node `GSheet`, substitua `COLE_AQUI_O_SPREADSHEET_ID` pelo ID da planilha (parte da URL entre `/d/` e `/edit`).
6. Use aba/intervalo `Alertas!A2:K`.
7. Cabecalho recomendado na linha 1:
   ```
   timestamp | evento | valor | temp | humidity | distance_cm | light | motion | wifi_ip | uptime_ms | last_error
   ```

### 6.2 E-mail (Gmail)

1. Conta Google -> **2-Step Verification** -> **App Passwords** -> gerar senha de app.
2. Node-RED -> node `e-mail`:
   - Server: `smtp.gmail.com`
   - Port: `465`
   - Secure: `true`
   - Userid: seu Gmail
   - Password: senha de app gerada (16 caracteres, sem espacos)
   - Recipient: e-mail destino

### 6.3 Testar alerta

No Wokwi, clique no sensor PIR para simular movimento. Em segundos:
- A linha aparece na planilha Google Sheets.
- O e-mail chega na caixa de entrada do recipient.

---

## Parte 7 — Bugs corrigidos no `umqtt/simple.py`

O cliente MQTT do projeto foi patcheado para corrigir tres bugs do `umqtt.simple` oficial que se manifestam em TLS e em brokers estritos como o Mosquitto 2.x:

1. **CONNECT 9 bytes em vez de 10**: faltava o `\x00` do "Protocol Name Length" big-endian. Brokers TCP toleram, TLS e Mosquitto 2.x nao.
2. **`sock.write(buf, n)` ignorado em SSLSocket**: substituido por `sock.write(bytes(buf[:n]))` em todos os pontos de escrita.
3. **SUBSCRIBE com varint no offset errado e Packet ID duplicado**: reescrito conforme spec MQTT 3.1.1 secao 3.8.

Adicionalmente: `_read_exact()` para reads robustos sobre SSL e `SSLContext.wrap_socket()` quando disponivel (caminho mbedTLS mais estavel em IDF 5.x).

---

## Observacoes finais

- O token Blynk antigo foi removido do `config.py` (codigo morto).
- Credenciais antigas (HiveMQ Cloud) **nao** estao mais em uso. Nao coloque tokens reais em repositorio publico.
- O dashboard HTTP local (`http://localhost:8180`) e independente do Node-RED Dashboard 2.0 e continua util para debug rapido.
- Sempre que reiniciar o PC, repita a sequencia dos 3 terminais (Mosquitto, Node-RED, Wokwi+upload) — eles nao iniciam sozinhos.
- Para parar tudo: `Ctrl+C` em cada terminal + `Wokwi: Stop Simulator` no VS Code.


# Mata qualquer node-red rodando (inclusive zumbis)
Get-Process -Name "node" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like "*node-red*" } | Stop-Process -Force
# Aguarda 2s para libertar a porta 1880
Start-Sleep -Seconds 2
# Sobe limpo, apontando explicitamente o userDir
node-red --userDir "$env:USERPROFILE\.node-red"