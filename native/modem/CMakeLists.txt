cmake_minimum_required(VERSION 3.16)
project(lorawan_host_modem LANGUAGES CXX)

if(NOT DEFINED RADIOLIB_SOURCE)
  message(FATAL_ERROR "Set RADIOLIB_SOURCE to the pinned RadioLib source directory")
endif()

set(CMAKE_POSITION_INDEPENDENT_CODE ON)
add_subdirectory("${RADIOLIB_SOURCE}" radiolib)
add_library(lorawan_modem SHARED host.cpp ru864.cpp)
target_compile_features(lorawan_modem PRIVATE cxx_std_20)
target_compile_options(lorawan_modem PRIVATE -Wall -Wextra -Wpedantic)
target_include_directories(lorawan_modem PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(lorawan_modem PRIVATE RadioLib)
