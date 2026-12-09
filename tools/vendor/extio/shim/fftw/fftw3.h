// pysdrlib's, not FFTW's: the two FFTW types the header of ExtIO_sddc's own DDC (Core/fft_mt_r2iq.h) declares members
// with. RadioHandler.cpp includes that header, but the DDC itself is not built (see no_fftw.cpp), so nothing of FFTW is
// needed beyond these names.
#pragma once

typedef float fftwf_complex[2];
typedef struct fftwf_plan_s* fftwf_plan;
