#pragma once

#include <stddef.h>
#include <stdint.h>

namespace Config {
// Serial and command protocol
constexpr uint32_t SERIAL_BAUD = 921600;
constexpr size_t SERIAL_TX_BUFFER_SIZE = 8192;
constexpr size_t COMMAND_LINE_SIZE = 24;

constexpr uint8_t FAST_SYNC_0 = 0xA5;
constexpr uint8_t FAST_SYNC_1 = 0x5A;
constexpr uint8_t RECORD_SYNC_0 = 0xA5;
constexpr uint8_t RECORD_SYNC_1 = 0x5B;

// ADC pins and channels
constexpr uint8_t FAST_GPIO = 34;
constexpr uint8_t FAST_ADC_CHANNEL = 6;
constexpr uint8_t WAVE_GPIO = 25;
constexpr uint8_t SELFTEST_GPIO = FAST_GPIO;

constexpr uint8_t RECORD_GPIO_COUNT = 6;
constexpr uint8_t RECORD_ADC_CHANNELS[RECORD_GPIO_COUNT] = {4, 5, 6, 7, 0, 3};
constexpr uint8_t DEFAULT_RECORD_MASK = 1 << 2;  // GPIO34

// ADC setup
constexpr uint32_t ADC_MAX_MV = 3300;
constexpr uint32_t ADC_CALIBRATION_VREF_MV = 1100;

// Sampling modes
constexpr uint32_t FAST_SAMPLE_RATE = 200000;
constexpr int FAST_DMA_BUFFER_COUNT = 8;
constexpr int FAST_DRAIN_READ_COUNT = 16;
constexpr int FAST_DMA_BUFFER_LENGTH = 1024;
constexpr int FAST_SAMPLE_COUNT = 16384;

constexpr uint32_t SLOW_SAMPLE_RATE_INTERVAL_US = 1000;
constexpr int SLOW_AVERAGE_READS = 8;

constexpr uint32_t RECORD_SAMPLE_RATE_ONE_CHANNEL = 20000;
constexpr uint32_t RECORD_SAMPLE_RATE_SHARED = 40000;
constexpr int RECORD_DMA_BUFFER_COUNT = 16;
constexpr int RECORD_SAMPLE_COUNT = 256;

// Test sine output on WAVE_GPIO
constexpr uint32_t WAVE_FREQUENCY_HZ = 100;
constexpr int WAVE_STEP_COUNT = 50;
constexpr uint32_t WAVE_TIMER_PERIOD_US =
    1000000U / (WAVE_FREQUENCY_HZ * WAVE_STEP_COUNT);
constexpr uint8_t WAVE_DAC_CENTER = 128;
constexpr uint8_t WAVE_DAC_AMPLITUDE = 90;

// Self-test settings
constexpr uint32_t SELFTEST_REPEAT_INTERVAL_MS = 3000;
constexpr uint32_t SELFTEST_SETTLE_DELAY_MS = 20;
constexpr int SELFTEST_AVERAGE_READS = 64;
constexpr int SELFTEST_ERROR_TOLERANCE_MV = 200;
constexpr uint8_t SELFTEST_DAC_CODES[] = {20, 64, 128, 192, 220};
constexpr int SELFTEST_DAC_CODE_COUNT = sizeof(SELFTEST_DAC_CODES) / sizeof(SELFTEST_DAC_CODES[0]);

// ESP32 restart state
constexpr uint32_t RTC_SAVE_MAGIC = 0x5C09E001;
constexpr uint8_t RECORD_CHANNEL_MASK_LIMIT = 63;

static_assert(WAVE_FREQUENCY_HZ <= 400,
              "The test sine is limited to 400 Hz by hardware testing");
static_assert(1000000U % (WAVE_FREQUENCY_HZ * WAVE_STEP_COUNT) == 0,
              "WAVE_FREQUENCY_HZ and WAVE_STEP_COUNT must form an exact timer period");

// Operation modes used in serial commands and the firmware loop
enum Mode { FAST, SLOW, RECORD, SELFTEST, LOGIC };
}  // namespace Config