// The conversion one build of loops.inl gives: hardware_convert.hpp's decode_samples, encode_samples and
// outside_samples, as function pointers (complex samples as interleaved floats). A member added here is added to the
// table at the end of loops.inl, in the same place
#pragma once

#include <cstddef>

#include "hardware_format.hpp"

namespace hw {

struct Convert {
    bool avx2;   // built with AVX2
    void (*decode)(const SampleFormat&, const unsigned char*, size_t, float*);
    void (*encode)(const SampleFormat&, const float*, size_t, unsigned char*);
    size_t (*outside)(const SampleFormat&, const float*, size_t);
};

extern const Convert convert_generic, convert_avx2;

}  // namespace hw
