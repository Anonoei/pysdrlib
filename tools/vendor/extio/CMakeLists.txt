# Copied to src/pysdrlib/extio/vendor/ by tools/vendor.py: edit it here.
cmake_minimum_required(VERSION 3.24)
project(sddc_core LANGUAGES C CXX)

# ExtIO_sddc's Core is the RX888 driver (USB, firmware upload, each radio's controls), but upstream only builds it as a
# static library behind a C API that doesn't expose it all. pysdrlib wraps its C++ classes directly, so it builds it as one
# shared library the extension resolves its symbols from at import time. Core's DDC (fft_mt_r2iq*.cpp, on FFTW) is left
# out: pysdrlib's extension gives it its own (shim/no_fftw.cpp says more), so FFTW isn't needed.

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
if(NOT MSVC)
    set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -Wall")
endif()

find_package(PkgConfig REQUIRED)
pkg_check_modules(LIBUSB REQUIRED libusb-1.0)

set(CORE ${CMAKE_CURRENT_SOURCE_DIR}/ExtIO_sddc/Core)
set(SHIM ${CMAKE_CURRENT_SOURCE_DIR}/shim)   # pysdrlib's own, from tools/vendor/extio/shim/

# Core's own CMakeLists.txt builds its driver on Cypress's (arch/win32, CyAPI) on Windows: pysdrlib builds the libusb one
# (arch/linux) everywhere, which WinUSB serves there, so it lists the sources itself
file(GLOB SRC ${CORE}/*.cpp ${CORE}/radio/*.cpp ${CORE}/pffft/*.cpp ${CORE}/arch/linux/*.c ${CORE}/arch/linux/*.cpp)
list(FILTER SRC EXCLUDE REGEX "/fft_mt_r2iq[^/]*\\.cpp$")
include(${CORE}/bin2h.cmake)
bin2h(SOURCE_FILE ${CORE}/../SDDC_FX3.img HEADER_FILE ${CMAKE_BINARY_DIR}/firmware.h VARIABLE_NAME firmware)
add_library(sddc_core SHARED ${SRC} ${SHIM}/usb_guard.cpp ${SHIM}/no_fftw.cpp)
# shim/fftw: the FFTW types Core's DDC header names (it is included, not built). The snapshot's root: usb_guard.cpp and
# no_fftw.cpp include ExtIO_sddc/... from there
target_include_directories(sddc_core PRIVATE ${SHIM}/fftw ${CMAKE_BINARY_DIR} ${CMAKE_CURRENT_SOURCE_DIR} ${LIBUSB_INCLUDE_DIRS})
target_compile_definitions(sddc_core PRIVATE _CRT_SECURE_NO_WARNINGS)
target_link_directories(sddc_core PRIVATE ${LIBUSB_LIBRARY_DIRS})
target_link_libraries(sddc_core PRIVATE ${LIBUSB_LIBRARIES})

# Core's mixer (pffft/pf_mixer.cpp, which RadioHandler links) has NEON code for ARM, which it uses when told to
if(CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64|ARM64)$")
    set_source_files_properties(${CORE}/pffft/pf_mixer.cpp PROPERTIES COMPILE_OPTIONS "-DPFFFT_ENABLE_NEON;-Wno-strict-aliasing")
endif()

if(MSVC)
    set(CMAKE_WINDOWS_EXPORT_ALL_SYMBOLS ON)   # the extension links against Core's classes
    set_target_properties(sddc_core PROPERTIES WINDOWS_EXPORT_ALL_SYMBOLS ON)
    # msvc/: the unistd.h and __attribute__ the C code expects. streaming.c uses C11 atomics
    target_include_directories(sddc_core PRIVATE ${SHIM}/msvc)
    target_compile_definitions(sddc_core PRIVATE _USE_MATH_DEFINES NOMINMAX)
    file(GLOB C_SRC ${CORE}/arch/linux/*.c)   # (per file: Visual Studio's generator has no per-language options)
    set_source_files_properties(${C_SRC} PROPERTIES COMPILE_OPTIONS "/std:c11;/experimental:c11atomics;/FImsvc_compat.h")
endif()

# See usb_guard.cpp: upstream's definitions get other names, and the guards take theirs.
set(DEVICE_DEFS usb_device_open=real_usb_device_open usb_device_control=real_usb_device_control
                usb_device_handle_events=real_usb_device_handle_events)
set(STREAMING_DEFS streaming_stop=real_streaming_stop streaming_close=real_streaming_close)
if(MSVC)
    # Windows has no kernel driver to ask about, and says so with an error upstream takes as a failed open. Neither of
    # streaming.c's branches for allocating buffers is Windows': Apple's (malloc) is the one that works there.
    list(APPEND DEVICE_DEFS libusb_kernel_driver_active=guarded_kernel_driver_active)
    list(APPEND STREAMING_DEFS __APPLE__)
endif()
set_source_files_properties(${CORE}/arch/linux/usb_device.c PROPERTIES COMPILE_DEFINITIONS "${DEVICE_DEFS}")
set_source_files_properties(${CORE}/arch/linux/streaming.c PROPERTIES COMPILE_DEFINITIONS "${STREAMING_DEFS}")
