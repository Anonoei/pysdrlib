#pragma once

// The names of RTL-SDR tuners by their number: librtlsdr's `rtlsdr_tuner`, which rtl_tcp also sends in its header

#include <cstdint>

namespace rtl {

inline const char* tuner_name(uint32_t type) {
    static const char* const NAMES[] = {"unknown", "E4000", "FC0012", "FC0013", "FC2580", "R820T", "R828D"};
    return type < sizeof NAMES / sizeof *NAMES ? NAMES[type] : nullptr;
}

}  // namespace rtl
