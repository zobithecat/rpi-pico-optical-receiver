idf_component_register(
    SRCS "main.c" "display.c" "net.c" "ui.c" "api_parse.c"
    INCLUDE_DIRS "."
    PRIV_REQUIRES esp_driver_gpio esp_driver_i2c esp_driver_ledc esp_driver_pcnt esp_driver_spi
                  esp_adc esp_lcd esp_wifi esp_netif esp_event esp_http_client esp_timer
                  nvs_flash json esp_app_format
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Werror -Wextra -Wno-unused-parameter)
