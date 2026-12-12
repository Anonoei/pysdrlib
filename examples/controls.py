"""Controls: what a radio can do (caps), gain as a fraction, in dB and by stage, and the rest of its settings. Every
device answers the same calls; one it doesn't have raises err.NotSupported. Runs on the simulated radio."""
import pysdrlib
from pysdrlib import units

sdr = pysdrlib.open("sim")

# --8<-- [start:caps]
caps = sdr.caps                          # refined for the attached unit once open
print(caps.freq, caps.rates)             # [Range]: tunable and sample-rate ranges (lo == hi: one discrete value)
print(caps.channels, caps.shared)        # channels per direction; what one setting changes
print(sdr.rx_gain_stages())              # {stage: GainStage}: the device's own gain stages, by its names
# --8<-- [end:caps]

# --8<-- [start:gain]
sdr.set_rx_gain(0.6)                     # a fraction of the device's range (0 least, 1 most): the portable call
sdr.set_rx_gain(units.dB(40))            # or in dB: a total the device splits across its stages...
sdr.set_rx_gain_db(16, stage="IF")       # ... or one stage, by its name
print(sdr.get_rx_gain(), sdr.get_rx_gain_db(), sdr.get_rx_gains_db())   # fraction, total dB, dB by stage
# --8<-- [end:gain]

# --8<-- [start:other]
print(sdr.rx_gain_modes(), sdr.settings())   # automatic gain modes, everything else the device has
for call in (lambda: sdr.set_rx_bandwidth(1.5e6),     # analog filter (caps.bandwidths)
             lambda: sdr.set_rx_gain_mode("agc")):   # the radio's own AGC, where it has one
    try:
        call()
    except pysdrlib.err.NotSupported as e:            # the simulator has neither
        print("not supported:", e)
sdr.set_freq_correction(14.8)            # ppm error of the reference: tuning (and continuous rates) corrected
sdr.dc_correction = True                 # remove the DC offset from what read() returns
# --8<-- [end:other]

# --8<-- [start:antennas]
print(sdr.rx_antennas())                 # the ports you can select ([]: there's only one)
print(sdr.rx_antenna_info())             # each port, and what the radio has been told is on it
# --8<-- [end:antennas]

# --8<-- [start:reference]
print(sdr.clock_sources())               # reference clocks to choose from ([]: no choice)
try:
    sdr.set_clock_source("external")
except pysdrlib.err.NotSupported as e:   # the simulator has only its own
    print("not supported:", e)
sdr.set_freq_correction(2.5, accuracy=0.1)   # ppm, and how well you know it
print(sdr.get_freq_correction())
# --8<-- [end:reference]

# --8<-- [start:power]
if "bias_t" in sdr.settings():           # only some radios have one (the simulator doesn't)
    sdr.set_bias_t(True)                 # DC power up the antenna cable, for an LNA or active antenna
# --8<-- [end:power]

# --8<-- [start:level]
sdr.initialize(freq=100e6, rate=2e6)
sdr.set_rx_gain(units.dB(30))
sdr.set_level_calibration(-42.0, accuracy=1.0)   # you measured it: dBm = dBFS - 42 at this gain, around this frequency
print(sdr.get_rx_context().level_offset)         # -42.0 while the gain and frequency still hold, otherwise None
# --8<-- [end:level]

# --8<-- [start:find-gain]
print(sdr.find_gain())                   # the highest gain that doesn't clip, found and set (a fraction, 0-1)
# --8<-- [end:find-gain]

# --8<-- [start:find-gain-snr]
# (the sim given a receiver's flaws: noise before the gain, the ADC's after it, distortion and DC)
sdr.configure(tones=[(100e3, -50), (130e3, -50)], noise=-70, adc_noise=-40, gain_ref=30, oip3=10, dc=0.01)
sdr.dc_correction = False                # (on above: the report is to see the radio's own DC)
report = sdr.find_gain(goal="snr", report=True)   # the least gain with the best SNR, below the one that clips
print(f"{report.gain_db:g} dB (clips above {report.clip_db:g}); SNR {report.snr_loss_db:.1f} dB from its best; "
      f"DC {report.dc_db:.0f} dB over the floor; distortion at {report.nonlinear_hz} Hz")
sdr.dc_correction = report.dc_db > 10    # DC doesn't go with gain: take it out
# --8<-- [end:find-gain-snr]

# --8<-- [start:time]
print(sdr.sensors())                     # what the radio measures of itself (the simulator: nothing)
if sdr.caps.timed_start:
    sdr.set_time(0.0)                    # at_pps=True: on the next PPS edge, for radios that share one
    sdr.start_rx(at=sdr.get_time() + 0.2)
    block, meta = sdr.read(1024, timeout=2.0, meta=True)
    print(meta.hw_time)                  # the time of its first sample
    sdr.stop_rx()
# --8<-- [end:time]

# --8<-- [start:strict]
try:
    sdr.set_rx_freq(20e9)                # a frequency the radio can't tune raises: nothing is moved
except pysdrlib.err.InvalidValue as e:
    print(e)
sdr.strict = True                        # a gain, receive rate or filter out of range raises too, instead of being clamped
# --8<-- [end:strict]
sdr.close()
