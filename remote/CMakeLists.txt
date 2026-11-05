cmake_minimum_required(VERSION 3.16)

# Wi-Fi credentials and the Pi address live in sdkconfig.secrets (git-ignored),
# layered over the committed defaults.
if(EXISTS "${CMAKE_CURRENT_LIST_DIR}/sdkconfig.secrets")
    set(SDKCONFIG_DEFAULTS "sdkconfig.defaults;sdkconfig.secrets")
else()
    set(SDKCONFIG_DEFAULTS "sdkconfig.defaults")
endif()

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(dsp_remote)
