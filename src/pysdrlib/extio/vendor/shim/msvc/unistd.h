// What ExtIO_sddc's libusb code takes from unistd.h, for MSVC (see its CMakeLists.txt)
#pragma once
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>   // struct timeval, which libusb takes (and LEAN_AND_MEAN leaves out of windows.h)
#include <windows.h>

static __inline int usleep(unsigned long us) { Sleep((us + 999) / 1000); return 0; }
static __inline unsigned sleep(unsigned seconds) { Sleep(seconds * 1000); return 0; }
