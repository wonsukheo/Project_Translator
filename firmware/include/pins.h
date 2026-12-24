#pragma once
#include <Arduino.h>
#include <driver/gpio.h>

// Verified reSpeaker Flex (XVF3800) + XIAO ESP32-S3 pinout
// Note: Wiki U20 schematic GPIO23/24/25/11/12 labels do NOT match ESP32-S3.

namespace FlexPins {
  // I2C Bus (4.7k pull-ups on carrier board)
  constexpr int I2C_SDA = D4;                      // Silicon GPIO5
  constexpr int I2C_SCL = D5;                      // Silicon GPIO6

  // I2S Bus (XVF3800 = Master, XIAO ESP32-S3 = Slave, 16 kHz / 2-ch / 32-bit)
  constexpr gpio_num_t I2S_DATA_RX = GPIO_NUM_43;  // D6 (I2S_DATA1: XVF3800 -> XIAO)
  constexpr gpio_num_t I2S_DATA_TX = GPIO_NUM_44;  // D7 (I2S_DATA0: XIAO -> codec, unused)
  constexpr gpio_num_t I2S_LRCK    = GPIO_NUM_7;   // D8 (WS / Frame Sync, 16 kHz)
  constexpr gpio_num_t I2S_BCLK    = GPIO_NUM_8;   // D9 (Bit Clock, 1.024 MHz)
  constexpr gpio_num_t I2S_MCLK    = GPIO_NUM_9;   // D10 (Unused while XIAO is slave)

  // Control pin (ESP32-S3 strapping pin — do NOT hold LOW during boot)
  constexpr gpio_num_t XVF_RST     = GPIO_NUM_3;   // D2

  // Verified I2C 7-bit addresses
  constexpr uint8_t I2C_ADDR_CODEC = 0x18;         // TI TLV320AIC3104
  constexpr uint8_t I2C_ADDR_XMOS  = 0x2C;         // XMOS XVF3800 (v1.0.4)
}