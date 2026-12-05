# Copied to src/pysdrlib/extio/vendor/ by tools/vendor.py: edit it here.
cmake_minimum_required(VERSION 3.24)
project(sddc_core LANGUAGES C CXX)

# ExtIO_sddc's Core is the RX888 driver (USB + firmware upload + DDC), but upstream only builds it as a
# static library behind a C API that doesn't expose it all. pysdrlib wraps its C++ classes directly, so
# build it as one shared library the extension can resolve its symbols from at import time.

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
if(NOT MSVC)
    set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -Wall")
endif()

# Variables Core/CMakeLists.txt expects its parent project to provide
option(USE_SIMD_OPTIMIZATIONS "enable SIMD optimizations" ON)
find_package(PkgConfig REQUIRED)
pkg_check_modules(LIBUSB REQUIRED libusb-1.0)
pkg_check_modules(LIBFFTW REQUIRED fftw3f)

# Core knows x86_64 and "arm*" only, and its ARM branch is 32-bit's (`-mfpu`, HWCAP_NEON). 64-bit ARM takes that branch
# under a name it accepts, then gets its own flags: NEON needs none there, and its capability bit is called ASIMD.
set(SDDC_AARCH64 OFF)
if(CMAKE_SYSTEM_PROCESSOR MATCHES "^(aarch64|arm64)$" AND NOT APPLE)
    set(SDDC_AARCH64 ON)
    set(CMAKE_SYSTEM_PROCESSOR "arm-aarch64")
endif()

set(CORE ${CMAKE_CURRENT_SOURCE_DIR}/ExtIO_sddc/Core)
set(SHIM ${CMAKE_CURRENT_SOURCE_DIR}/shim)   # pysdrlib's own, from tools/vendor/extio/shim/

if(NOT MSVC)
    add_subdirectory(ExtIO_sddc/Core)   # -> SDDC_CORE (static)

    if(SDDC_AARCH64)
        set_source_files_properties(${CORE}/fft_mt_r2iq_neon.cpp TARGET_DIRECTORY SDDC_CORE PROPERTIES COMPILE_FLAGS "")
        set_source_files_properties(${CORE}/pffft/pf_mixer.cpp TARGET_DIRECTORY SDDC_CORE
                                    PROPERTIES COMPILE_FLAGS "-DPFFFT_ENABLE_NEON -Wno-strict-aliasing")
        set_source_files_properties(${CORE}/fft_mt_r2iq.cpp TARGET_DIRECTORY SDDC_CORE
                                    PROPERTIES COMPILE_DEFINITIONS "HWCAP_NEON=HWCAP_ASIMD")
    endif()
    set(SDDC_SCOPE TARGET_DIRECTORY SDDC_CORE)

    add_library(sddc_core SHARED ${SHIM}/usb_guard.cpp)   # everything else is in SDDC_CORE
    target_link_libraries(sddc_core PRIVATE "$<LINK_LIBRARY:WHOLE_ARCHIVE,SDDC_CORE>")
else()
    # On MSVC Core builds its driver on Cypress's (arch/win32, CyAPI). pysdrlib builds the libusb one (arch/linux)
    # instead, which WinUSB serves, so it lists the sources itself rather than using Core's CMakeLists.txt.
    set(CMAKE_WINDOWS_EXPORT_ALL_SYMBOLS ON)   # the extension links against Core's classes
    set(SDDC_SCOPE "")
    file(GLOB SRC ${CORE}/*.cpp ${CORE}/radio/*.cpp ${CORE}/pffft/*.cpp ${CORE}/arch/linux/*.c ${CORE}/arch/linux/*.cpp)
    include(${CORE}/bin2h.cmake)
    bin2h(SOURCE_FILE ${CORE}/../SDDC_FX3.img HEADER_FILE ${CMAKE_BINARY_DIR}/firmware.h VARIABLE_NAME firmware)
    add_library(sddc_core SHARED ${SRC} ${SHIM}/usb_guard.cpp)
    set_source_files_properties(${CORE}/fft_mt_r2iq_avx.cpp PROPERTIES COMPILE_OPTIONS /arch:AVX)
    set_source_files_properties(${CORE}/fft_mt_r2iq_avx2.cpp PROPERTIES COMPILE_OPTIONS /arch:AVX2)
    set_source_files_properties(${CORE}/fft_mt_r2iq_avx512.cpp PROPERTIES COMPILE_OPTIONS /arch:AVX512)
    # msvc/: the unistd.h and __attribute__ the C code expects. streaming.c uses C11 atomics
    target_include_directories(sddc_core PRIVATE ${SHIM}/msvc ${CMAKE_BINARY_DIR} ${LIBUSB_INCLUDE_DIRS} ${LIBFFTW_INCLUDE_DIRS})
    target_compile_definitions(sddc_core PRIVATE _CRT_SECURE_NO_WARNINGS _USE_MATH_DEFINES NOMINMAX)
    file(GLOB C_SRC ${CORE}/arch/linux/*.c)   # (per file: Visual Studio's generator has no per-language options)
    set_source_files_properties(${C_SRC} PROPERTIES COMPILE_OPTIONS "/std:c11;/experimental:c11atomics;/FImsvc_compat.h")
    list(REMOVE_ITEM LIBFFTW_LIBRARIES m)   # some vcpkg fftw3f.pc files name Unix's maths library
    target_link_directories(sddc_core PRIVATE ${LIBUSB_LIBRARY_DIRS} ${LIBFFTW_LIBRARY_DIRS})
    target_link_libraries(sddc_core PRIVATE ${LIBUSB_LIBRARIES} ${LIBFFTW_LIBRARIES})
endif()
target_include_directories(sddc_core PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})   # usb_guard.cpp includes ExtIO_sddc/... via the link here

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
set_source_files_properties(${CORE}/arch/linux/usb_device.c ${SDDC_SCOPE} PROPERTIES COMPILE_DEFINITIONS "${DEVICE_DEFS}")
set_source_files_properties(${CORE}/arch/linux/streaming.c ${SDDC_SCOPE} PROPERTIES COMPILE_DEFINITIONS "${STREAMING_DEFS}")
