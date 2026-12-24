// ESP32 instrument firmware: analog scope + 8-channel logic analyzer on one serial port.
// Scope settings: include/scope_config.h. Logic analyzer settings: include/config.h.
#include <Arduino.h>
#include <driver/i2s.h>
#include <driver/adc.h>
#include <esp_adc_cal.h>
#include <esp_timer.h>
#include <soc/syscon_struct.h>

#include "scope_config.h"
#include "config.h"
#include "i2s_comm.h"
#include "dma_ring.h"
#include "stream.h"

using Config::FAST;
using Config::SLOW;
using Config::RECORD;
using Config::SELFTEST;
using Config::LOGIC;

RTC_NOINIT_ATTR static uint32_t savedMagic, savedMode, savedMask, savedWave;

static int mode = FAST;
static uint8_t mask = Config::DEFAULT_RECORD_MASK;
static esp_adc_cal_characteristics_t cal;
static esp_timer_handle_t waveTimer;
static bool waveOn = false;
static QueueHandle_t events;
// Allocated only in the analog modes: the logic analyzer needs this RAM for its TX queue.
static uint16_t *samples;
constexpr size_t SAMPLES_BYTES = Config::FAST_SAMPLE_COUNT * sizeof(uint16_t);

static void genStep(void *) {
  static int i = 0;
  const float angle = TWO_PI * i / Config::WAVE_STEP_COUNT;
  dacWrite(Config::WAVE_GPIO,
           (uint8_t)(Config::WAVE_DAC_CENTER + Config::WAVE_DAC_AMPLITUDE * sinf(angle)));
  i = (i + 1) % Config::WAVE_STEP_COUNT;
}

static void setWave(bool on) {
  if (mode == SELFTEST || mode == LOGIC) on = false;
  if (on == waveOn) return;
  waveOn = on;
  if (on) esp_timer_start_periodic(waveTimer, Config::WAVE_TIMER_PERIOD_US);
  else esp_timer_stop(waveTimer);
}

static void request(int m, int k, int w) {
  if (m < FAST || m > LOGIC || k < 1 || k > Config::RECORD_CHANNEL_MASK_LIMIT) return;
  if (m != mode || (m == RECORD && k != mask)) {
    savedMagic = Config::RTC_SAVE_MAGIC;
    savedMode = m;
    savedMask = k;
    savedWave = w;
    Serial.flush();
    ESP.restart();
  }
  setWave(w);
}

static void readCommand() {
  static char line[Config::COMMAND_LINE_SIZE];
  static int len = 0;
  while (Serial.available()) {
    char c = Serial.read();
    if (c != '\n') {
      if (len < (int)sizeof(line) - 1) line[len++] = c;
      continue;
    }
    line[len] = 0;
    len = 0;
    int m, k, w;
    if (sscanf(line, "M%d %d %d", &m, &k, &w) == 3) request(m, k, w);
    else if (sscanf(line, "C%d", &k) == 1) request(RECORD, k, waveOn);
  }
}

// ---- logic analyzer mode ----
// Commands are read on core 0, so a busy capture on core 1 cannot block a mode change.
static void commandTask(void *) {
  for (;;) {
    readCommand();
    delay(10);
  }
}

static void startLogic() {
  if (!stream_init()) {
    Serial.println("transport init FAILED");
    return;
  }
  sample_clock_start(SAMPLE_HZ);
  test_signal_start(TEST_SIGNAL_HZ);
  i2s_comm_init();
  if (!dma_ring_init(stream_on_samples)) {
    Serial.println("ring init FAILED (out of DMA memory or no interrupt)");
    return;
  }
  dma_ring_start();
}

static void startI2S(uint32_t rate, adc1_channel_t first, int count, int len, QueueHandle_t *q) {
  i2s_config_t cfg = {};
  cfg.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX | I2S_MODE_ADC_BUILT_IN);
  cfg.sample_rate = rate;
  cfg.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  cfg.channel_format = I2S_CHANNEL_FMT_ONLY_LEFT;
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.dma_buf_count = count;
  cfg.dma_buf_len = len;
  i2s_driver_install(I2S_NUM_0, &cfg, q ? 32 : 0, q);
  i2s_set_adc_mode(ADC_UNIT_1, first);
  i2s_adc_enable(I2S_NUM_0);
}

static void startRecord() {
  uint8_t list[Config::RECORD_GPIO_COUNT];
  int n = 0;
  for (int i = 0; i < Config::RECORD_GPIO_COUNT; i++) {
    if (mask & (1 << i)) {
      list[n++] = Config::RECORD_ADC_CHANNELS[i];
      adc1_config_channel_atten((adc1_channel_t)Config::RECORD_ADC_CHANNELS[i], ADC_ATTEN_DB_12);
    }
  }

  const uint32_t sampleRate = n == 1
                                  ? Config::RECORD_SAMPLE_RATE_ONE_CHANNEL
                                  : Config::RECORD_SAMPLE_RATE_SHARED;
  startI2S(sampleRate, (adc1_channel_t)list[0], Config::RECORD_DMA_BUFFER_COUNT,
           Config::RECORD_SAMPLE_COUNT, &events);

  // Scan selected channels in turn using the ADC pattern table.
  uint32_t tab[2] = {0, 0};
  for (int i = 0; i < n; i++) {
    tab[i / 4] |= (uint32_t)((list[i] << 4) | 0x0F) << (24 - 8 * (i % 4));
  }
  SYSCON.saradc_ctrl.sar1_patt_len = n - 1;
  SYSCON.saradc_sar1_patt_tab[0] = tab[0];
  SYSCON.saradc_sar1_patt_tab[1] = tab[1];
  SYSCON.saradc_ctrl.sar1_patt_p_clear = 1;
  SYSCON.saradc_ctrl.sar1_patt_p_clear = 0;
}

void setup() {
  Serial.setTxBufferSize(Config::SERIAL_TX_BUFFER_SIZE);
  Serial.begin(Config::SERIAL_BAUD);

  esp_timer_create_args_t args = {};
  args.callback = genStep;
  args.name = "gen";
  esp_timer_create(&args, &waveTimer);

  bool wave = false;
  if (savedMagic == Config::RTC_SAVE_MAGIC) {
    mode = savedMode;
    mask = savedMask;
    wave = savedWave;
  }

  if (mode == LOGIC) {
    startLogic();
    xTaskCreatePinnedToCore(commandTask, "cmd", 4096, NULL, 6, NULL, 0);
    return;
  }

  samples = (uint16_t *)malloc(SAMPLES_BYTES);
  if (!samples) ESP.restart();

  if (mode == FAST || mode == RECORD) {
    adc1_config_width(ADC_WIDTH_BIT_12);
    esp_adc_cal_characterize(ADC_UNIT_1, ADC_ATTEN_DB_12, ADC_WIDTH_BIT_12,
                             Config::ADC_CALIBRATION_VREF_MV, &cal);
  } else {
    analogSetAttenuation(ADC_11db);
  }

  if (mode == FAST) {
    adc1_config_channel_atten((adc1_channel_t)Config::FAST_ADC_CHANNEL, ADC_ATTEN_DB_12);
    startI2S(Config::FAST_SAMPLE_RATE, (adc1_channel_t)Config::FAST_ADC_CHANNEL,
             Config::FAST_DMA_BUFFER_COUNT, Config::FAST_DMA_BUFFER_LENGTH, NULL);
  } else if (mode == RECORD) {
    startRecord();
  }
  setWave(wave);
}

static void fastLoop() {
  static uint32_t burst = 0;
  size_t got = 0;

  // Drain DMA bursts queued before the latest one.
  for (int i = 0; i < Config::FAST_DRAIN_READ_COUNT; i++) {
    i2s_read(I2S_NUM_0, samples, Config::FAST_DMA_BUFFER_LENGTH * 2,
             &got, portMAX_DELAY);
  }
  i2s_read(I2S_NUM_0, samples, SAMPLES_BYTES, &got, portMAX_DELAY);
  if (got != SAMPLES_BYTES) return;

  for (int i = 0; i < Config::FAST_SAMPLE_COUNT; i += 2) {
    uint16_t a = esp_adc_cal_raw_to_voltage(samples[i + 1] & 0x0FFF, &cal);
    uint16_t b = esp_adc_cal_raw_to_voltage(samples[i] & 0x0FFF, &cal);
    samples[i] = a;
    samples[i + 1] = b;
  }

  const uint8_t *bytes = (const uint8_t *)samples;
  uint8_t head[6] = {Config::FAST_SYNC_0, Config::FAST_SYNC_1};
  memcpy(head + 2, &burst, 4);
  uint8_t sum = head[2] + head[3] + head[4] + head[5];
  for (size_t i = 0; i < SAMPLES_BYTES; i++) sum += bytes[i];
  Serial.write(head, sizeof(head));
  Serial.write(bytes, SAMPLES_BYTES);
  Serial.write(sum);
  burst++;
}

static void slowLoop() {
  static uint32_t nextUs = micros();
  if ((int32_t)(micros() - nextUs) < 0) return;
  nextUs += Config::SLOW_SAMPLE_RATE_INTERVAL_US;

  uint32_t sum = 0;
  for (int i = 0; i < Config::SLOW_AVERAGE_READS; i++) {
    sum += analogReadMilliVolts(Config::FAST_GPIO);
  }
  Serial.printf("%lu,%lu\n", (unsigned long)millis(),
                (unsigned long)(sum / Config::SLOW_AVERAGE_READS));
}

static void recordLoop() {
  static uint32_t sampleIndex = 0;
  static uint8_t frame[7 + 2 * Config::RECORD_SAMPLE_COUNT + 1] = {
      Config::RECORD_SYNC_0, Config::RECORD_SYNC_1};
  uint16_t *raw = samples;

  size_t got = 0;
  i2s_read(I2S_NUM_0, raw, Config::RECORD_SAMPLE_COUNT * 2, &got, portMAX_DELAY);
  if (got != Config::RECORD_SAMPLE_COUNT * 2) return;

  i2s_event_t event;
  while (xQueueReceive(events, &event, 0)) {
    if (event.type == I2S_EVENT_RX_Q_OVF) {
      sampleIndex += Config::RECORD_SAMPLE_COUNT;
    }
  }

  frame[2] = mask;
  memcpy(frame + 3, &sampleIndex, 4);
  for (int i = 0; i < Config::RECORD_SAMPLE_COUNT; i++) {
    uint16_t r = raw[i ^ 1];
    uint16_t mv = min(esp_adc_cal_raw_to_voltage(r & 0x0FFF, &cal),
                      (uint32_t)Config::ADC_MAX_MV);
    uint16_t out = (r & 0xF000) | mv;
    memcpy(frame + 7 + 2 * i, &out, 2);
  }

  uint8_t sum = 0;
  for (int i = 2; i < (int)sizeof(frame) - 1; i++) sum += frame[i];
  frame[sizeof(frame) - 1] = sum;
  Serial.write(frame, sizeof(frame));
  sampleIndex += Config::RECORD_SAMPLE_COUNT;
}

// Jumper GPIO25 to GPIO34.
static void selftestLoop() {
  static uint32_t last = 0;
  if (last && millis() - last < Config::SELFTEST_REPEAT_INTERVAL_MS) return;

  int failures = 0;
  Serial.println("\ncode  expected_mV  read_mV  error  result");
  for (int i = 0; i < Config::SELFTEST_DAC_CODE_COUNT; i++) {
    const uint8_t code = Config::SELFTEST_DAC_CODES[i];
    dacWrite(Config::WAVE_GPIO, code);
    delay(Config::SELFTEST_SETTLE_DELAY_MS);

    uint32_t sum = 0;
    for (int sample = 0; sample < Config::SELFTEST_AVERAGE_READS; sample++) {
      sum += analogReadMilliVolts(Config::SELFTEST_GPIO);
    }

    const int got = sum / Config::SELFTEST_AVERAGE_READS;
    const int expected = code * Config::ADC_MAX_MV / 255;
    const bool ok = abs(got - expected) <= Config::SELFTEST_ERROR_TOLERANCE_MV;
    if (!ok) failures++;
    Serial.printf("%4d  %11d  %7d  %5d  %s\n", code, expected, got,
                  got - expected, ok ? "PASS" : "FAIL");
  }

  Serial.println(failures
                     ? "SELF-TEST FAILED (check the GPIO25 -> GPIO34 jumper)"
                     : "SELF-TEST PASSED");
  last = millis();
}

void loop() {
  if (mode == LOGIC) {
    delay(1000);                 // capture and commands run in their own tasks
    return;
  }
  readCommand();
  switch (mode) {
    case FAST:
      fastLoop();
      break;
    case SLOW:
      slowLoop();
      break;
    case RECORD:
      recordLoop();
      break;
    case SELFTEST:
      selftestLoop();
      break;
  }
}
