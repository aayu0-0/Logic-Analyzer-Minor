#pragma once
#include <stdint.h>

// ---------------- pins ----------------
#define CLK_OUT   22          // LEDC sample clock out
#define CLK_IN    23          // jumper from CLK_OUT, feeds I2S clock input
#define CLK_LOOPBACK 0        // 1 = feed the clock to the I2S input inside the chip: no GPIO22 -> GPIO23 jumper
                              //     (experimental: try it if the stream stalls and the jumper is suspect)
#define TEST_OUT  2           // test signal, jumper to CH0 (GPIO21)

// CH0..CH15 -> GPIO. Only the first NUM_CHANNELS are used by the app.
static const int LA_PINS[16] = {21,19,18,5,4,15,13,12,14,27,26,25,33,32,35,34};

// ---------------- capture ----------------
#define SAMPLE_HZ       5000000UL   // sample clock
#define TEST_SIGNAL_HZ  10000UL     // self-test square wave on TEST_OUT (100 kHz makes ~400 KB/s of RLE: too much for UART)
#define NUM_CHANNELS    8           // I2S runs 16-bit; we keep the low byte

// ---------------- DMA ring ----------------
#define NBUF            8                       // ring size (descriptors)
#define BUF_BYTES       4000                    // bytes per descriptor
#define WORDS_PER_BUF   (BUF_BYTES / 4)         // 32-bit words per buffer
#define SAMPLES_PER_BUF (WORDS_PER_BUF * 2)     // 2 samples per word

// ---------------- streaming ----------------
#define TX_BAUD          921600UL   // UART to the PC. CH340 can do 2000000, CP2102N 3000000
#define TX_QUEUE_BYTES   (96 * 1024)// packets waiting for the link (heap). 96 KB = ~1.7 s of slack at 55 KB/s.
                                    // WiFi transport shrinks it automatically if the heap cannot spare that much
#define TX_QUEUE_RESERVE (100 * 1024)// heap that must stay free after the queue is allocated (DMA ring, WiFi, lwIP)
#define FLUSH_MS         20         // max age of buffered data before it is sent anyway
#define STATS_MS         1000       // period of the STATS frame

// ---------------- transport select ----------------
#define USE_WIFI         1          // 1 = send frames over WiFi (TCP), 0 = UART (TX_BAUD)
#define WIFI_AP_MODE     0          // 1 = the ESP32 makes its own network: join WIFI_AP_SSID from the laptop and connect
                                    //     to 192.168.4.1:5000. No router, no secrets.h, strongest and steadiest link.
#define WIFI_AP_SSID     "ESP32-LogicAnalyzer"
#define WIFI_AP_PASS     "logic1234"   // 8 characters or more
#define WIFI_AP_CHANNEL  1             // 1, 6 or 11 are the usual clean 2.4 GHz channels
// WiFi credentials live in include/secrets.h, which is NOT committed (.gitignore).
// Copy include/secrets.h.example to include/secrets.h and fill in WIFI_SSID / WIFI_PASS.
#if USE_WIFI && !WIFI_AP_MODE
  #if __has_include("secrets.h")
    #include "secrets.h"
  #else
    #error "include/secrets.h is missing: copy include/secrets.h.example to include/secrets.h and set WIFI_SSID / WIFI_PASS (or set USE_WIFI 0 for UART)"
  #endif
#endif
#define WIFI_TCP_PORT    5000       // ESP32 listens here; the laptop connects
#define WIFI_HOSTNAME    "esp32-la" // laptop can also use esp32-la.local
#define WIFI_DIAG_MS     5000       // serial diagnostics period (max write time, queue peak, RSSI, heap)
#define WIFI_FORCE_HT20  1          // 1 = 20 MHz channel only: more robust than 40 MHz on a crowded 2.4 GHz band,
                                    // and plenty for this stream (it needs well under 1 Mbit/s)
