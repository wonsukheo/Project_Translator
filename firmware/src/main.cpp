#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <WiFiMulti.h>
#include <WiFiUdp.h>
#include <ESPmDNS.h>
#include <driver/i2s_std.h>
#include <freertos/stream_buffer.h>
#include <stdlib.h>
#include <string.h>

#if __has_include("credentials.h")
  #include "credentials.h"
#else
  #error "Missing include/credentials.h! Define WIFI_SSID, WIFI_PASS, PC_IP, and PC_PORT."
#endif
#include "pins.h"

constexpr bool SEND_MONO_R          = true;  // true: Channel R only (~32 KB/s), false: L+R (~64 KB/s)
constexpr uint8_t PKT_AUDIO         = 0x01;  // stereo 16-bit PCM (L, R)
constexpr uint8_t PKT_DOA           = 0x02;
constexpr uint8_t PKT_AUDIO_MONO    = 0x03;  // mono 16-bit PCM (R)
constexpr size_t STREAM_BUF_BYTES   = 64 * 1024;
constexpr uint32_t DOA_POLL_MS      = 200;
constexpr uint16_t UDP_DISCOVERY_PORT = 5001;
constexpr const char* PROJECT_TAG     = "RESPEAKER_FLEX";
constexpr const char* DISCOVER_MAGIC  = "RESPEAKER_DISCOVER|RESPEAKER_FLEX";
constexpr const char* DISCOVER_PREFIX = "RESPEAKER_SERVER:";

struct __attribute__((packed)) PacketHeader {
  uint8_t magic0;
  uint8_t magic1;
  uint8_t type;
  uint8_t reserved;
  uint32_t length;
};

struct __attribute__((packed)) DoaPayload {
  uint32_t esp_ms;
  uint16_t doa_deg;     // 0..359 or 0xFFFF when silent
  uint16_t speech;      // 0 = silent, 1 = speech detected
  float auto_az_deg;    // auto-selected beam angle (deg), -1 on failure
  float auto_energy;    // auto-selected beam speech energy
};

WiFiMulti wifiMulti;
WiFiUDP udp;
i2s_chan_handle_t rx_chan = nullptr;
StreamBufferHandle_t audioBuf = nullptr;
volatile uint32_t droppedBytes = 0;

bool xmosReadBytes(uint8_t resid, uint8_t cmd, uint8_t* out, uint8_t readLen) {
  for (int attempt = 0; attempt < 3; attempt++) {
    Wire.beginTransmission(FlexPins::I2C_ADDR_XMOS);
    Wire.write(resid);
    Wire.write((uint8_t)(cmd | 0x80));
    Wire.write((uint8_t)(readLen + 1));
    if (Wire.endTransmission() != 0) return false;

    uint8_t expect = (uint8_t)(readLen + 1);
    uint8_t got = Wire.requestFrom(FlexPins::I2C_ADDR_XMOS, expect);
    if (got < expect) return false;

    uint8_t status = Wire.read();
    if (status == 0) {
      for (uint8_t i = 0; i < readLen; i++) out[i] = Wire.read();
      return true;
    }
    while (Wire.available()) Wire.read();
    if (status != 64) return false;
    delay(2);
  }
  return false;
}

bool readDoaPacket(DoaPayload& p) {
  p.esp_ms = millis();
  p.doa_deg = 0xFFFF;
  p.speech = 0;
  p.auto_az_deg = -1.0f;
  p.auto_energy = 0.0f;

  uint8_t rawDoa[4] = {0};
  if (!xmosReadBytes(20, 18, rawDoa, 4)) return false;
  uint16_t angle = 0, speech = 0;
  memcpy(&angle, rawDoa, 2);
  memcpy(&speech, rawDoa + 2, 2);
  p.doa_deg = (angle <= 359) ? angle : 0xFFFF;
  p.speech = speech;

  uint8_t rawAz[16] = {0};
  if (xmosReadBytes(33, 75, rawAz, 16)) {
    float autoRad = 0.0f;
    memcpy(&autoRad, rawAz + 12, 4);
    p.auto_az_deg = autoRad * 57.2957795f;
  }

  uint8_t rawEn[16] = {0};
  if (xmosReadBytes(33, 80, rawEn, 16)) {
    float autoEn = 0.0f;
    memcpy(&autoEn, rawEn + 12, 4);
    p.auto_energy = autoEn;
  }
  return true;
}

IPAddress getSubnetBroadcast() {
  IPAddress ip = WiFi.localIP();
  IPAddress mask = WiFi.subnetMask();
  return IPAddress(
    static_cast<uint8_t>(ip[0] | ~mask[0]),
    static_cast<uint8_t>(ip[1] | ~mask[1]),
    static_cast<uint8_t>(ip[2] | ~mask[2]),
    static_cast<uint8_t>(ip[3] | ~mask[3])
  );
}

void sendDiscoverTo(const IPAddress& dest) {
  udp.beginPacket(dest, UDP_DISCOVERY_PORT);
  udp.write(reinterpret_cast<const uint8_t*>(DISCOVER_MAGIC), strlen(DISCOVER_MAGIC));
  udp.endPacket();
}

bool discoverServerUDP(IPAddress& outIp, uint16_t& outPort, uint32_t timeoutMs = 500) {
  // Drain stale UDP packets
  while (udp.parsePacket() > 0) {
    uint8_t junk[64];
    while (udp.available()) udp.read(junk, sizeof(junk));
  }

  // Send to both limited broadcast and subnet broadcast (works on iPhone /28 & Android /24)
  sendDiscoverTo(IPAddress(255, 255, 255, 255));
  IPAddress subnetBcast = getSubnetBroadcast();
  if (subnetBcast != IPAddress(255, 255, 255, 255)) {
    sendDiscoverTo(subnetBcast);
  }

  uint32_t start = millis();
  const size_t prefixLen = strlen(DISCOVER_PREFIX);
  while (millis() - start < timeoutMs) {
    int pktSize = udp.parsePacket();
    if (pktSize > 0) {
      char buf[96] = {0};
      int len = udp.read(buf, sizeof(buf) - 1);
      if (len >= (int)prefixLen && strncmp(buf, DISCOVER_PREFIX, prefixLen) == 0) {
        char* portStr = buf + prefixLen;
        int parsedPort = atoi(portStr);
        const char* serverName = "unknown";

        char* sep1 = strchr(portStr, '|');
        if (sep1 != nullptr) {
          *sep1 = '\0';
          char* tag = sep1 + 1;
          char* sep2 = strchr(tag, '|');
          if (sep2 != nullptr) {
            *sep2 = '\0';
            serverName = sep2 + 1;
          }
          if (strcmp(tag, PROJECT_TAG) != 0) {
            continue;
          }
        }

        outIp = udp.remoteIP();
        outPort = (parsedPort > 0 && parsedPort <= 65535) ? (uint16_t)parsedPort : PC_PORT;
        Serial.printf("UDP discovered server -> %s:%u (%s)\n",
                      outIp.toString().c_str(), outPort, serverName);
        return true;
      }
    }
    delay(15);
  }            
  return false; 
}

bool resolveServer(IPAddress& outIp, uint16_t& outPort) {
  // 1) UDP discovery (best for phone hotspots & changing laptop IPs)
  if (discoverServerUDP(outIp, outPort)) return true;

  // 2) mDNS fallback
#ifdef PC_MDNS_HOST
  IPAddress mdnsIp = MDNS.queryHost(PC_MDNS_HOST, 800);
  if (mdnsIp != IPAddress((uint32_t)0)) {
    outIp = mdnsIp;
    outPort = PC_PORT;
    Serial.printf("mDNS resolved %s.local -> %s:%u\n", PC_MDNS_HOST, outIp.toString().c_str(), outPort);
    return true;
  }
#endif

  // 3) Hardcoded PC_IP fallback
  outPort = PC_PORT;
  return outIp.fromString(PC_IP);
}

bool writeAll(WiFiClient& client, const uint8_t* data, size_t len) {
  size_t sent = 0;
  while (sent < len) {
    if (!client.connected()) return false;
    int w = client.write(data + sent, len - sent);
    if (w <= 0) return false;
    sent += (size_t)w;
  }
  return true;
}

bool sendPacket(WiFiClient& client, uint8_t type, const uint8_t* payload, uint32_t len) {
  PacketHeader hdr = { 0xAA, 0x55, type, 0x00, len };
  if (!writeAll(client, reinterpret_cast<const uint8_t*>(&hdr), sizeof(hdr))) return false;
  return writeAll(client, payload, len);
}

void i2sTask(void* arg) {
  static int32_t rawBuf[512];
  static int16_t pcmBuf[512];

  // Drop startup spike (~128 ms)
  for (int i = 0; i < 8; i++) {
    size_t b = 0;
    i2s_channel_read(rx_chan, rawBuf, sizeof(rawBuf), &b, pdMS_TO_TICKS(500));
  }

  while (true) {
    size_t bytes = 0;
    esp_err_t err = i2s_channel_read(rx_chan, rawBuf, sizeof(rawBuf), &bytes, pdMS_TO_TICKS(500));
    if (err != ESP_OK || bytes == 0) continue;

    size_t samples = bytes / sizeof(int32_t);
    size_t outSamples = 0;
    for (size_t i = 0; i + 1 < samples; i += 2) {
      if (SEND_MONO_R) {
        pcmBuf[outSamples++] = (int16_t)(rawBuf[i + 1] >> 16);
      } else {
        pcmBuf[outSamples++] = (int16_t)(rawBuf[i] >> 16);
        pcmBuf[outSamples++] = (int16_t)(rawBuf[i + 1] >> 16);
      }
    }

    size_t outBytes = outSamples * sizeof(int16_t);
    size_t sent = xStreamBufferSend(audioBuf, pcmBuf, outBytes, 0);
    if (sent < outBytes) droppedBytes += (outBytes - sent);
  }
}

void txTask(void* arg) {
  static uint8_t txBuf[2048];
  WiFiClient client;
  uint32_t lastRetry = 0, lastDoa = 0, lastLog = 0;
  bool wasConnected = true;
  const uint8_t audioPktType = SEND_MONO_R ? PKT_AUDIO_MONO : PKT_AUDIO;

  while (true) {
    if (WiFi.status() != WL_CONNECTED) {
      wasConnected = false;
      wifiMulti.run();
    } else {
      if (!wasConnected) {
        wasConnected = true;
        udp.stop();
        udp.begin(UDP_DISCOVERY_PORT);
        Serial.printf("Wi-Fi reconnected: %s | IP: %s\n",
                      WiFi.SSID().c_str(), WiFi.localIP().toString().c_str());
      }
      if (!client.connected() && millis() - lastRetry > 2000) {
        lastRetry = millis();
        IPAddress targetIp;
        uint16_t targetPort = PC_PORT;
        if (resolveServer(targetIp, targetPort) && client.connect(targetIp, targetPort)) {
          client.setNoDelay(true);
          Serial.printf("TCP connected to %s:%u (%s)!\n",
                        targetIp.toString().c_str(), targetPort,
                        SEND_MONO_R ? "MONO-R" : "STEREO");
        } else {
          Serial.println("TCP connect failed, retrying...");
        }
      }
    }

    size_t got = xStreamBufferReceive(audioBuf, txBuf, sizeof(txBuf), pdMS_TO_TICKS(40));
    if (got > 0 && client.connected()) {
      if (!sendPacket(client, audioPktType, txBuf, (uint32_t)got)) {
        client.stop();
        Serial.println("TCP audio send failed, reconnecting...");
      }
    }

    if (millis() - lastDoa >= DOA_POLL_MS) {
      lastDoa = millis();
      DoaPayload doa;
      if (readDoaPacket(doa)) {
        if (client.connected()) {
          if (!sendPacket(client, PKT_DOA, reinterpret_cast<const uint8_t*>(&doa), sizeof(doa))) {
            client.stop();
          }
        }
        if (millis() - lastLog >= 1000) {
          lastLog = millis();
          Serial.printf("DOA=%u | speech=%u | az=%.1f | energy=%.0f | dropped=%lu\n",
                        doa.doa_deg, doa.speech, doa.auto_az_deg,
                        doa.auto_energy, (unsigned long)droppedBytes);
        }
      }
    }
  }
}

void setup() {
  Serial.begin(115200);
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 4000) delay(10);

  Wire.begin(FlexPins::I2C_SDA, FlexPins::I2C_SCL);
  Wire.setTimeOut(20);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  wifiMulti.addAP(WIFI_SSID, WIFI_PASS);
#ifdef WIFI_SSID_2
  wifiMulti.addAP(WIFI_SSID_2, WIFI_PASS_2);
#endif
#ifdef WIFI_SSID_3
  wifiMulti.addAP(WIFI_SSID_3, WIFI_PASS_3);
#endif

  Serial.print("Connecting Wi-Fi");
  while (wifiMulti.run() != WL_CONNECTED) {
    delay(300);
    Serial.print(".");
  }
  Serial.printf("\nConnected to %s! IP: %s | RSSI: %d dBm\n",
                WiFi.SSID().c_str(), WiFi.localIP().toString().c_str(), WiFi.RSSI());

  udp.begin(UDP_DISCOVERY_PORT);
  if (MDNS.begin("respeaker-flex")) {
    Serial.println("mDNS started: respeaker-flex.local");
  }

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

  audioBuf = xStreamBufferCreate(STREAM_BUF_BYTES, 512);
  xTaskCreatePinnedToCore(i2sTask, "i2sTask", 4096, nullptr, 5, nullptr, 1);
  xTaskCreatePinnedToCore(txTask,  "txTask",  4096, nullptr, 3, nullptr, 0);
}

void loop() {
  delay(1000);
}