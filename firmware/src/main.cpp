#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <driver/i2s_std.h>
#include <freertos/stream_buffer.h>
#include "credentials.h"
#include "pins.h"

constexpr size_t STREAM_BUF_BYTES = 64 * 1024; // ~1s stereo 16kHz 16-bit buffer
i2s_chan_handle_t rx_chan = nullptr;
StreamBufferHandle_t audioBuf = nullptr;
volatile uint32_t droppedBytes = 0;

void i2sTask(void* arg) {
  static int32_t rawBuf[512]; // 256 stereo frames (~16 ms @ 16 kHz)
  static int16_t pcmBuf[512]; // 256 stereo frames = 1024 bytes

  // Drop first ~128 ms to avoid the 0x78000000 startup click
  for (int i = 0; i < 8; i++) {
    size_t b = 0;
    i2s_channel_read(rx_chan, rawBuf, sizeof(rawBuf), &b, pdMS_TO_TICKS(500));
  }

  int32_t peakL = 0, peakR = 0;
  uint32_t blocks = 0;

  while (true) {
    size_t bytes = 0;
    esp_err_t err = i2s_channel_read(rx_chan, rawBuf, sizeof(rawBuf), &bytes, pdMS_TO_TICKS(500));
    if (err != ESP_OK || bytes == 0) continue;

    size_t samples = bytes / sizeof(int32_t);
    for (size_t i = 0; i + 1 < samples; i += 2) {
      int16_t l = (int16_t)(rawBuf[i] >> 16);
      int16_t r = (int16_t)(rawBuf[i + 1] >> 16);
      pcmBuf[i] = l;
      pcmBuf[i + 1] = r;
      if (abs(l) > peakL) peakL = abs(l);
      if (abs(r) > peakR) peakR = abs(r);
    }

    size_t outBytes = samples * sizeof(int16_t);
    size_t sent = xStreamBufferSend(audioBuf, pcmBuf, outBytes, 0);
    if (sent < outBytes) {
      droppedBytes += (outBytes - sent);
    }

    if (++blocks >= 62) { // ~1 second
      Serial.printf("peakL=%5ld | peakR=%5ld | dropped=%lu\n",
                    (long)peakL, (long)peakR, (unsigned long)droppedBytes);
      peakL = peakR = 0;
      blocks = 0;
    }
  }
}

void txTask(void* arg) {
  static uint8_t txBuf[2048];
  WiFiClient client;
  uint32_t lastRetry = 0;

  while (true) {
    if (!client.connected() && millis() - lastRetry > 1000) {
      lastRetry = millis();
      if (client.connect(PC_IP, PC_PORT)) {
        client.setNoDelay(true);
        Serial.println("TCP connected to PC!");
      } else {
        Serial.println("TCP connect failed, retrying...");
      }
    }

    size_t got = xStreamBufferReceive(audioBuf, txBuf, sizeof(txBuf), pdMS_TO_TICKS(100));
    if (got > 0 && client.connected()) {
      client.write(txBuf, got);
    }
  }
}

void setup() {
  Serial.begin(115200);
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 4000) delay(10);

  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Connecting Wi-Fi");
  while (WiFi.status() != WL_CONNECTED) {
    delay(300);
    Serial.print(".");
  }
  Serial.printf("\nConnected! IP: %s | RSSI: %d dBm\n",
                WiFi.localIP().toString().c_str(), WiFi.RSSI());

  i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_SLAVE);
  chan_cfg.dma_desc_num = 8;
  chan_cfg.dma_frame_num = 256;
  ESP_ERROR_CHECK(i2s_new_channel(&chan_cfg, nullptr, &rx_chan));

  i2s_std_config_t std_cfg = {
    .clk_cfg  = I2S_STD_CLK_DEFAULT_CONFIG(16000),
    .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO),
    .gpio_cfg = {
      .mclk = I2S_GPIO_UNUSED,
      .bclk = FlexPins::I2S_BCLK,
      .ws   = FlexPins::I2S_LRCK,
      .dout = I2S_GPIO_UNUSED,
      .din  = FlexPins::I2S_DATA_RX,
      .invert_flags = { false, false, false },
    },
  };
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(rx_chan, &std_cfg));
  ESP_ERROR_CHECK(i2s_channel_enable(rx_chan));

  audioBuf = xStreamBufferCreate(STREAM_BUF_BYTES, 1024);
  xTaskCreatePinnedToCore(i2sTask, "i2sTask", 4096, nullptr, 5, nullptr, 1);
  xTaskCreatePinnedToCore(txTask,  "txTask",  4096, nullptr, 2, nullptr, 0);
}

void loop() {
  delay(1000);
}