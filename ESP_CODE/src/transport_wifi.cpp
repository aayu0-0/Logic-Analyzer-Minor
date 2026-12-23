#include <Arduino.h>
#include "config.h"

#if USE_WIFI
#include <WiFi.h>
#include <ESPmDNS.h>
#include <esp_wifi.h>
#include "freertos/message_buffer.h"
#include "packet.h"
#include "transport.h"
#include "dma_ring.h"

// WiFi transport: the ESP32 is a TCP server, the laptop connects to it.
// Same byte stream as the UART version (frames from packet.h), so la_decode.py
// decodes it unchanged:   python la_decode.py tcp://<esp-ip>:5000
//
// Two ways to get a link (config.h):
//   WIFI_AP_MODE 0  station: the ESP32 joins your router/hotspot (credentials in secrets.h)
//   WIFI_AP_MODE 1  access point: the ESP32 makes its own network, the laptop joins it and
//                   connects to 192.168.4.1. No router in the path.
//
// Producer (core 1) never blocks: frames go into a message buffer. A task on
// core 0 owns the socket. With no client connected, frames are discarded; the
// decoder re-baselines on the next frame it sees (sample index keeps counting).
//
// Diagnostics (serial monitor, every WIFI_DIAG_MS, printed even when nothing was sent):
//   client / no client : is the laptop connected
//   tx B/s             : bytes written to the socket. A flat 0 to 1 KB/s line is about 1.3 KB/s
//                        of heartbeat frames, so far less than that means no samples arrive
//   max write          : slowest s_client.write(). Hundreds of ms = lwIP send buffer was full
//   queue peak         : highest fill of the TX message buffer. Near 100 % = drops happen
//   rssi / stations    : station mode: signal strength (worse than about -70 dBm is weak);
//                        access-point mode: number of connected laptops
//   dma buf/s          : sample buffers completed by the I2S DMA; normal is SAMPLE_HZ / SAMPLES_PER_BUF
//                        (2500 at 5 MHz). Far lower means the sample clock path is stalling
//   heap min           : lowest free heap since boot. Under ~20 KB means the queue is too big
// A write that takes over 500 ms also prints its own line immediately (at most one per second).

static MessageBufferHandle_t s_mb;
static size_t                s_mb_cap;
static WiFiServer s_server(WIFI_TCP_PORT);
static WiFiClient s_client;
static bool       s_was_connected;

#if WIFI_AP_MODE
  #define LINK_FMT "stations %d"
  static inline int link_value() { return (int)WiFi.softAPgetStationNum(); }
  static inline bool wifi_up()   { return true; }
#else
  #define LINK_FMT "rssi %d dBm"
  static inline int link_value() { return (int)WiFi.RSSI(); }
  static inline bool wifi_up()   { return WiFi.status() == WL_CONNECTED; }
#endif

// diagnostics, touched only by tx_task
static uint32_t d_bytes, d_writes, d_max_write_us, d_slow_writes, d_last_ms, d_last_slow_ms;
static uint32_t d_last_produced;
static bool     d_first = true;
static size_t   d_min_free = (size_t)-1;

static void diag_report() {
  uint32_t now = millis();
  if (now - d_last_ms < WIFI_DIAG_MS) return;
  uint32_t dt = now - d_last_ms;
  d_last_ms = now;

  uint32_t prod = dma_ring_produced();
  uint32_t buf_s = (uint32_t)((uint64_t)(uint32_t)(prod - d_last_produced) * 1000 / dt);
  uint32_t normal = (uint32_t)(SAMPLE_HZ / SAMPLES_PER_BUF);
  d_last_produced = prod;

  uint32_t peak = 0;
  if (d_min_free != (size_t)-1 && s_mb_cap) {
    size_t used = (d_min_free < s_mb_cap) ? (s_mb_cap - d_min_free) : 0;
    peak = (uint32_t)((100ULL * used) / s_mb_cap);
  }
  Serial.printf("[wifi] %s, tx %lu B/s, max write %lu ms, writes>100ms %lu, queue peak %lu%%, " LINK_FMT
                ", dma %lu buf/s, heap min %u KB\n",
                s_was_connected ? "client" : "no client",
                (unsigned long)((uint64_t)d_bytes * 1000 / dt),
                (unsigned long)(d_max_write_us / 1000),
                (unsigned long)d_slow_writes,
                (unsigned long)peak,
                link_value(),
                (unsigned long)buf_s,
                (unsigned)(ESP.getMinFreeHeap() / 1024));
  if (!d_first && buf_s < normal / 2)                    // first period includes start-up, so skip it
    Serial.printf("[dma] only %lu of %lu sample buffers/s are arriving: the sample clock is stalling, "
                  "this is not WiFi. Check the GPIO%d -> GPIO%d jumper (or try CLK_LOOPBACK 1) and the USB cable/power\n",
                  (unsigned long)buf_s, (unsigned long)normal, (int)CLK_OUT, (int)CLK_IN);
  d_first = false;
  d_bytes = d_writes = d_max_write_us = d_slow_writes = 0;
  d_min_free = (size_t)-1;
}

static void check_client() {
  bool up = s_client.connected();
  if (s_was_connected && !up) {                          // the laptop went away (or the socket died)
    s_client.stop();
    Serial.println("[wifi] client disconnected");
  }
  s_was_connected = up;
  if (!up) {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
    WiFiClient c = s_server.accept();
#else
    WiFiClient c = s_server.available();
#endif
    if (c) {
      c.setNoDelay(true);
      s_client = c;
      s_was_connected = true;
      Serial.printf("[wifi] client connected: %s\n", s_client.remoteIP().toString().c_str());
    }
  }
}

static void tx_task(void *) {
  static uint8_t frame[PKT_FRAME_MAX];
  uint32_t last_wifi_try = 0;
  d_last_ms = millis();
  d_last_produced = dma_ring_produced();
  for (;;) {
    size_t n = xMessageBufferReceive(s_mb, frame, sizeof frame, pdMS_TO_TICKS(50));

    if (!wifi_up()) {                                    // station mode: keep the link alive
      if (millis() - last_wifi_try > 5000) { WiFi.reconnect(); last_wifi_try = millis(); }
      continue;                                          // frame (if any) is dropped
    }
    check_client();
    diag_report();
    if (!n || !s_client) continue;                       // nobody listening: drop

    size_t fr = xMessageBufferSpacesAvailable(s_mb);     // free space right after taking a frame
    if (fr < d_min_free) d_min_free = fr;

    uint32_t t0 = micros();
    size_t w = s_client.write(frame, n);
    uint32_t wt = micros() - t0;
    if (wt > d_max_write_us) d_max_write_us = wt;
    if (wt > 100000) d_slow_writes++;
    if (wt > 500000 && millis() - d_last_slow_ms > 1000) {
      d_last_slow_ms = millis();
      Serial.printf("[wifi] slow write: %lu ms (queue free %u of %u B, " LINK_FMT ")\n",
                    (unsigned long)(wt / 1000), (unsigned)xMessageBufferSpacesAvailable(s_mb),
                    (unsigned)s_mb_cap, link_value());
    }
    d_writes++;
    d_bytes += (uint32_t)w;

    if (w != n) {                                        // socket died mid-frame
      s_client.stop();
      Serial.println("[wifi] write failed, client dropped");
    }
  }
}

bool transport_init() {
  Serial.begin(115200);                                  // logs only, no frames here

  // Ask for TX_QUEUE_BYTES, but always leave TX_QUEUE_RESERVE of heap for the DMA ring, WiFi and
  // lwIP. If one contiguous block that big is not available, step down 8 KB at a time.
  // Created before WiFi starts, while the heap is still unfragmented.
  size_t freeh = ESP.getFreeHeap();
  size_t room  = freeh > TX_QUEUE_RESERVE ? freeh - TX_QUEUE_RESERVE : 0;
  size_t want  = TX_QUEUE_BYTES < room ? TX_QUEUE_BYTES : room;
  if (want < 16 * 1024) want = 16 * 1024;
  s_mb = nullptr;
  while (want >= 16 * 1024 && !(s_mb = xMessageBufferCreate(want))) want -= 8 * 1024;
  if (!s_mb) { want = 8 * 1024; s_mb = xMessageBufferCreate(want); }
  if (!s_mb) return false;
  s_mb_cap = want;
  Serial.printf("\n[wifi] TX queue %u KB (free heap %u KB)\n",
                (unsigned)(s_mb_cap / 1024), (unsigned)(ESP.getFreeHeap() / 1024));

#if WIFI_AP_MODE
  // The ESP32 is the access point: the laptop joins WIFI_AP_SSID and connects to 192.168.4.1.
  WiFi.mode(WIFI_AP);
  if (!WiFi.softAP(WIFI_AP_SSID, WIFI_AP_PASS, WIFI_AP_CHANNEL, 0, 2)) {
    Serial.println("[wifi] access point failed to start (the password must be 8 characters or more)");
    return false;
  }
  #if WIFI_FORCE_HT20
  esp_wifi_set_bandwidth(WIFI_IF_AP, WIFI_BW_HT20);
  #endif
  Serial.printf("[wifi] access point \"%s\" on channel %d (password in config.h), address %s\n",
                WIFI_AP_SSID, WIFI_AP_CHANNEL, WiFi.softAPIP().toString().c_str());
  s_server.begin();
  Serial.printf("[wifi] listening on port %d: join that network, then connect the app to %s:%d\n",
                WIFI_TCP_PORT, WiFi.softAPIP().toString().c_str(), WIFI_TCP_PORT);
#else
  WiFi.mode(WIFI_STA);
  #if WIFI_FORCE_HT20
  esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT20);     // 20 MHz channel: fewer losses than 40 MHz when crowded
  #endif
  WiFi.setSleep(false);                                  // no modem sleep: lower latency, more throughput
  WiFi.setHostname(WIFI_HOSTNAME);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  Serial.printf("[wifi] connecting to %s", WIFI_SSID);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED) {
    if (millis() - t0 > 20000) { Serial.println("\n[wifi] connect timeout (check SSID/password, 2.4 GHz only)"); return false; }
    delay(250); Serial.print('.');
  }
  Serial.printf("\n[wifi] connected, IP %s, rssi %d dBm\n", WiFi.localIP().toString().c_str(), (int)WiFi.RSSI());
  if (MDNS.begin(WIFI_HOSTNAME)) MDNS.addService("lalogic", "tcp", WIFI_TCP_PORT);

  s_server.begin();
  Serial.printf("[wifi] listening on port %d\n[wifi] on the laptop: python la_decode.py tcp://%s:%d\n",
                WIFI_TCP_PORT, WiFi.localIP().toString().c_str(), WIFI_TCP_PORT);
#endif

  return xTaskCreatePinnedToCore(tx_task, "la_tx", 6144, NULL, 5, NULL, 0) == pdPASS;
}

bool transport_send(const uint8_t *frame, size_t len, void *) {
  return xMessageBufferSend(s_mb, frame, len, 0) == len;
}
#endif  // USE_WIFI
