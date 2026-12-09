// pysdrlib's, not ExtIO_sddc's. Core's DDC (fft_mt_r2iq*.cpp, on FFTW) is left out of the build: pysdrlib gives
// RadioHandlerClass::Init a DDC of its own (csrc/pysdrlib_native/extio: ExtIODevice's, on include/dsp/ddc.hpp), so the
// one Init would otherwise make is never made. What Core names of it is here: the base class's constructor (in
// fft_mt_r2iq.cpp upstream), and fft_mt_r2iq's members, which do nothing.
#include "ExtIO_sddc/Core/fft_mt_r2iq.h"

r2iqControlClass::r2iqControlClass() {
    r2iqOn = false;
    randADC = false;
    sideband = false;
    mdecimation = 0;
    mratio[0] = 1;   // 1, 2, 4, 8, 16...
    for (int i = 1; i < NDECIDX; i++) mratio[i] = mratio[i - 1] * 2;
}

fft_mt_r2iq::fft_mt_r2iq() : r2iqControlClass(), filterHw(nullptr) {}
fft_mt_r2iq::~fft_mt_r2iq() {}
float fft_mt_r2iq::setFreqOffset(float) { return 0.0f; }
void fft_mt_r2iq::Init(float, ringbuffer<int16_t>*, ringbuffer<float>*) {}
void fft_mt_r2iq::TurnOn() {}
void fft_mt_r2iq::TurnOff() {}
bool fft_mt_r2iq::IsOn() { return false; }
