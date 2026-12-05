cmake_minimum_required(VERSION 3.16)
project(uhd_pysdrlib LANGUAGES C CXX)

# libuhd for the B2xx family, the X300/X310 and the X410, built from pysdrlib's trimmed UHD snapshot (see PROVENANCE): only the files a
# build of those reads, plus the outputs of UHD's Python code generators (generated/), so this needs neither
# Python nor UHD's own CMake. This file is tools/vendor/uhd/CMakeLists.txt, copied here by tools/vendor.py
# together with sources.cmake (the source list, from a traced upstream build): edit it there, not here.

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_VISIBILITY_PRESET hidden)
set(CMAKE_VISIBILITY_INLINES_HIDDEN ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

set(UHD_SNAPSHOT ${CMAKE_CURRENT_SOURCE_DIR})
include(${UHD_SNAPSHOT}/sources.cmake)
# NI-RIO (an X310 over PCIe) only on Linux: the list was traced there, and elsewhere upstream's stand-in is built
if(NOT CMAKE_SYSTEM_NAME STREQUAL "Linux")
    list(TRANSFORM UHD_SOURCES REPLACE "nirio_driver_iface_linux" "nirio_driver_iface_unsupported")
endif()

# sources.cmake sets VENDOR_VERSION ("4.9.0.0": the upstream tag the snapshot was taken from)
string(REPLACE "." ";" _v ${VENDOR_VERSION})
list(GET _v 0 UHD_VERSION_MAJOR)
list(GET _v 1 UHD_VERSION_API)
list(GET _v 2 UHD_VERSION_ABI)
list(GET _v 3 UHD_VERSION_PATCH)
math(EXPR UHD_VERSION_ADDED "${UHD_VERSION_MAJOR} * 1000000 + ${UHD_VERSION_API} * 10000 + ${UHD_VERSION_ABI} * 100 + ${UHD_VERSION_PATCH}")

find_package(Threads REQUIRED)
# The only compiled Boost libraries libuhd links (upstream also asks for program_options and
# unit_test_framework, which --as-needed drops). serialization: the X410's RPC client. chrono: Boost.Thread's sleeps call it in some Boost versions
# (1.83's), where --as-needed drops it from others
find_package(Boost 1.71 REQUIRED COMPONENTS chrono filesystem serialization thread)
find_package(PkgConfig REQUIRED)
pkg_check_modules(LIBUSB REQUIRED IMPORTED_TARGET libusb-1.0)

# ------------------------------------------------------------------ platform probes (as upstream's lib/*/CMakeLists.txt)
include(CheckCXXSourceCompiles)
include(CheckSymbolExists)
include(CheckIncludeFileCXX)

set(CMAKE_REQUIRED_LIBRARIES Threads::Threads)
check_cxx_source_compiles("#include <pthread.h>
    int main(){ struct sched_param sp; pthread_setschedparam(pthread_self(), SCHED_RR, &sp); return 0; }" HAVE_PTHREAD_SETSCHEDPARAM)
check_cxx_source_compiles("#include <pthread.h>
    int main(){ pthread_t pt; pthread_setname_np(pt, \"test\"); return 0; }" HAVE_PTHREAD_SETNAME)
check_cxx_source_compiles("#include <pthread.h>
    int main(){ pthread_t pt; cpu_set_t cs; pthread_setaffinity_np(pt, sizeof(cpu_set_t), &cs); return 0; }" HAVE_PTHREAD_SETAFFINITY_NP)
set(CMAKE_REQUIRED_LIBRARIES ${CMAKE_DL_LIBS})
check_cxx_source_compiles("#include <dlfcn.h>
    int main(){ dlopen(0, 0); return 0; }" HAVE_DLOPEN)
unset(CMAKE_REQUIRED_LIBRARIES)
check_cxx_source_compiles("#include <ifaddrs.h>
    int main(){ struct ifaddrs *ifap; getifaddrs(&ifap); return 0; }" HAVE_GETIFADDRS)
check_include_file_cxx(emmintrin.h HAVE_EMMINTRIN_H)
check_symbol_exists(log2 "cmath" HAVE_LOG2)

set(CMAKE_REQUIRED_INCLUDES ${LIBUSB_INCLUDE_DIRS})
set(CMAKE_REQUIRED_LIBRARIES ${LIBUSB_LINK_LIBRARIES})
set(LIBUSB_DEFS)
foreach(fn libusb_error_name libusb_handle_events_timeout_completed libusb_strerror)
    string(TOUPPER "HAVE_${fn}" var)
    check_symbol_exists(${fn} "libusb.h" ${var})
    if(${var})
        list(APPEND LIBUSB_DEFS ${var}=1)
    endif()
endforeach()
unset(CMAKE_REQUIRED_INCLUDES)
unset(CMAKE_REQUIRED_LIBRARIES)

macro(pick out)   # pick(<var> COND1 DEF1 COND2 DEF2 ... FALLBACK): first DEFn whose CONDn is true
    set(_args ${ARGN})
    list(POP_BACK _args _fallback)
    set(${out} ${_fallback})
    while(_args)
        list(POP_FRONT _args _cond _def)
        if(${_cond})
            set(${out} ${_def})
            break()
        endif()
    endwhile()
endmacro()
pick(PRIO_DEF HAVE_PTHREAD_SETSCHEDPARAM HAVE_PTHREAD_SETSCHEDPARAM HAVE_THREAD_PRIO_DUMMY)
pick(NAME_DEF HAVE_PTHREAD_SETNAME HAVE_PTHREAD_SETNAME HAVE_THREAD_SETNAME_DUMMY)
pick(AFF_DEF HAVE_PTHREAD_SETAFFINITY_NP HAVE_PTHREAD_SETAFFINITY_NP HAVE_THREAD_SETAFFINITY_DUMMY)
pick(DL_DEF HAVE_DLOPEN HAVE_DLOPEN HAVE_LOAD_MODULES_DUMMY)
pick(IFADDR_DEF HAVE_GETIFADDRS HAVE_GETIFADDRS HAVE_IF_ADDRS_DUMMY)

set(H ${UHD_SNAPSHOT}/src/host)
set_source_files_properties(${H}/lib/utils/thread.cpp PROPERTIES COMPILE_DEFINITIONS "${PRIO_DEF};${NAME_DEF};${AFF_DEF}")
set_source_files_properties(${H}/lib/utils/load_modules.cpp PROPERTIES COMPILE_DEFINITIONS "${DL_DEF}")
set_source_files_properties(${H}/lib/transport/if_addrs.cpp PROPERTIES COMPILE_DEFINITIONS "${IFADDR_DEF}")
set_source_files_properties(${H}/lib/transport/libusb1_zero_copy.cpp PROPERTIES COMPILE_DEFINITIONS "${LIBUSB_DEFS}")
set_source_files_properties(${H}/lib/utils/paths.cpp PROPERTIES
    COMPILE_DEFINITIONS "UHD_LIB_DIR=\"lib\";UHD_PKG_PATH=\"${CMAKE_INSTALL_PREFIX}\"")
if(HAVE_EMMINTRIN_H)
    if(NOT MSVC)
        set_source_files_properties(${UHD_MSSE2_SOURCES} PROPERTIES COMPILE_OPTIONS -msse2)
    endif()
    list(APPEND UHD_SOURCES ${UHD_MSSE2_SOURCES})
endif()
list(APPEND UHD_SOURCES ${UHD_O3DNDEBUGFPICWALLWEXTRAWSIGNCOMPARE_SOURCES})   # (the one C file, x300/cdecode.c)

# Built for size (-Os), which takes more than a third off the X series' code, except what samples pass through
if(NOT MSVC)
    string(REPLACE "-O3" "-Os" CMAKE_C_FLAGS_RELEASE "${CMAKE_C_FLAGS_RELEASE}")
    string(REPLACE "-O3" "-Os" CMAKE_CXX_FLAGS_RELEASE "${CMAKE_CXX_FLAGS_RELEASE}")
    set(UHD_HOT_SOURCES ${UHD_SOURCES})
    # (and where packets are handled: the B2xx's, and the streamers the X series uses)
    list(FILTER UHD_HOT_SOURCES INCLUDE REGEX "/lib/(convert|transport)/|/b200_io_impl[.]cpp|/rfnoc_(rx|tx)_streamer[.]cpp")
    set_property(SOURCE ${UHD_HOT_SOURCES} APPEND PROPERTY COMPILE_OPTIONS -O3)
endif()

# rpclib: how the host talks to an X410's own computer (upstream's lib/deps/rpclib)
set(RPCLIB ${H}/lib/deps/rpclib)
file(GLOB RPCLIB_SOURCES ${RPCLIB}/lib/rpc/*.cc ${RPCLIB}/lib/rpc/detail/*.cc)
add_library(uhd_rpclib OBJECT ${RPCLIB_SOURCES})
target_include_directories(uhd_rpclib PRIVATE ${RPCLIB}/include ${RPCLIB}/include/rpc ${UHD_INCLUDE_DIRS})
target_link_libraries(uhd_rpclib PRIVATE Boost::headers Threads::Threads)
if(MSVC)
    target_compile_definitions(uhd_rpclib PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX VC_EXTRALEAN _CRT_SECURE_NO_WARNINGS
        _CRT_NONSTDC_NO_DEPRECATE _WIN32_WINNT=0x0601 _GNU_SOURCE ASIO_HAS_STD_ADDRESSOF ASIO_HAS_STD_ARRAY
        ASIO_HAS_CSTDINT ASIO_HAS_STD_SHARED_PTR ASIO_HAS_STD_TYPE_TRAITS)
endif()

# ------------------------------------------------------------------ the two files that record the host/compiler
set(ENABLE_USB ON)
set(UHD_VERSION ${UHD_VERSION_ADDED})
set(UHD_USER_CONF_FILE "uhd.conf")
if(UNIX)
    set(UHD_SYS_CONF_FILE "/etc/uhd/uhd.conf")
else()
    set(UHD_SYS_CONF_FILE "C:/ProgramData/uhd/uhd.conf")
endif()
configure_file(${H}/include/config.h.in ${CMAKE_CURRENT_BINARY_DIR}/include/config.h)

string(TIMESTAMP UHD_BUILD_DATE "%a, %d %b %Y %H:%M:%S" UTC)
set(UHD_C_COMPILER "${CMAKE_C_COMPILER_ID} ${CMAKE_C_COMPILER_VERSION}")
set(UHD_CXX_COMPILER "${CMAKE_CXX_COMPILER_ID} ${CMAKE_CXX_COMPILER_VERSION}")
set(UHD_C_FLAGS "${CMAKE_C_FLAGS}")
set(UHD_CXX_FLAGS "${CMAKE_CXX_FLAGS}")
set(PKG_DATA_DIR "share/uhd")
set(_uhd_enabled_components "LibUHD;LibUHD - C API;USB;B200;X300;MPMD;X400 (pysdrlib)")
configure_file(${H}/lib/build_info.cpp ${CMAKE_CURRENT_BINARY_DIR}/lib/build_info.cpp @ONLY)

# ------------------------------------------------------------------ resources: the X410's (ZBX) calibration data
list(APPEND CMAKE_MODULE_PATH ${H}/cmake/Modules)
set(UHD_BINARY_DIR ${CMAKE_CURRENT_BINARY_DIR})   # UHD's CMakeRC writes cmrc.hpp under it
include(CMakeRC)
set(RC ${H}/lib/rc)
file(GLOB UHD_CAL_FILES ${RC}/cal/*.cal)
cmrc_add_resource_library(uhd-resources ALIAS uhd_rc NAMESPACE rc WHENCE ${RC} ${UHD_CAL_FILES})
set_property(TARGET uhd-resources PROPERTY POSITION_INDEPENDENT_CODE ON)

# ------------------------------------------------------------------ libuhd
add_library(uhd SHARED ${UHD_SOURCES} $<TARGET_OBJECTS:uhd_rpclib>)
# generated/include: headers UHD's configure step renders (uhd/version.hpp). Without it, only an installed UHD's headers
# (/usr/include/uhd, whatever their version) let the library compile
target_include_directories(uhd PRIVATE ${UHD_SNAPSHOT}/generated/include ${UHD_INCLUDE_DIRS})
target_compile_definitions(uhd PRIVATE
    HAVE_CONFIG_H UHD_DLL_EXPORTS
    BOOST_ERROR_CODE_HEADER_ONLY BOOST_ASIO_HAS_STD_STRING_VIEW BOOST_ASIO_DISABLE_STD_EXPERIMENTAL_STRING_VIEW
    UHD_LOG_MIN_LEVEL=1 UHD_LOG_CONSOLE_LEVEL=2 UHD_LOG_FILE_LEVEL=2 UHD_LOG_CONSOLE_COLOR)
target_link_libraries(uhd PRIVATE
    Boost::chrono Boost::filesystem Boost::serialization Boost::thread Boost::headers
    PkgConfig::LIBUSB Threads::Threads ${CMAKE_DL_LIBS} uhd_rc)
set_target_properties(uhd PROPERTIES
    VERSION ${UHD_VERSION_MAJOR}.${UHD_VERSION_API}.${UHD_VERSION_ABI} SOVERSION ${UHD_VERSION_MAJOR})
if(MSVC)   # (as upstream: windows.h must not bring in the old winsock.h, nor min/max macros)
    target_compile_definitions(uhd PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX VC_EXTRALEAN _CRT_SECURE_NO_WARNINGS
        _WIN32_WINNT=0x0601)
    # (the one file that took `timeval` from the winsock.h now left out)
    set_property(SOURCE ${H}/lib/transport/libusb1_base.cpp APPEND PROPERTY COMPILE_OPTIONS /FIwinsock2.h)
endif()
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    # catch a missing source or library here rather than at import time; drop libraries nothing uses
    target_link_options(uhd PRIVATE -Wl,--no-undefined -Wl,--as-needed)
endif()
