// NiceMCU-32S-DEV 2.8" IPS (ESP32, XH-32S module): fixed on-board wiring.
// Source: github.com/NiceMCU-01/NiceMCU-32S-DEV_2.8IPS (board_config.h and schematic V2.0).
#pragma once

#define BOARD_LCD_W 240
#define BOARD_LCD_H 320

#define BOARD_LCD_MOSI 13
#define BOARD_LCD_CLK 14
#define BOARD_LCD_CS 15
#define BOARD_LCD_DC 12
#define BOARD_LCD_TP_RST 2    // reset shared by the ST7789 and the touch controller
#define BOARD_LCD_BL 25       // backlight, active high

#define BOARD_TP_SDA 33
#define BOARD_TP_SCL 32
#define BOARD_TP_INT 36       // input only, active low
#define BOARD_TP_ADDR 0x15    // CST816D

// Light sensor: 3V3 - 1M - IO34 - (1M || LDR) - GND. Brighter = lower voltage.
// (The vendor demo calls it VBAT; it is not a battery input.)
#define BOARD_LDR 34

// RGB LED: anodes on 3V3 through 1k, cathodes on these pins -> active low
#define BOARD_LED_R 4
#define BOARD_LED_G 16
#define BOARD_LED_B 17
