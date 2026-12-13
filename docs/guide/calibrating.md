# Calibrating a radio

A radio takes time to start, and the figure differs by radio and unit. pysdrlib measures it once with
`pysdrlib calibrate`, and a server applies it at every open, so the first start is as exact as the hundredth.

## Timed starts and where the time goes

`start_rx(at=)` and `start_tx(at=)` (`start_rx_at`, `start_tx_at`) start a stream at a time.

| Radio | `at` is | Accuracy |
| --- | --- | --- |
| One with a clock and timed streams (a USRP: `caps.timed_start`, `caps.timed_tx`) | the radio's clock (`set_time`) | to the sample; measured on a B210: the first received sample within 6 us of `at`, and a burst 12 us after it, 0.1 us between runs |
| Any other | the computer's clock (`time.time()`) | the extension waits without the GIL and starts early by what the radio takes (`rx_start_latency`); a transmit is held in the queue until `at` less what the vendor library and USB hold (`tx_pipeline`), and `tx_start_latency` |

Without a measured figure a radio learns its receive latency from its first start (the first one is never exact, and one
more than two seconds ahead starts the stream once, to time it). A figure kept in the radio's entry removes that.

## Measuring

```
pysdrlib calibrate latency rx hackrf                   # a receive start to its first sample: any radio, no antenna
pysdrlib calibrate latency tx b210 --freq 915M         # how early a start by the computer's clock releases the transmit queue
pysdrlib calibrate latency loopback b210 --freq 915M   # the radio's own transmit-to-receive time (caps.tx_rx_latency)
pysdrlib calibrate tx b210                             # I/Q balance and LO leakage of the transmitter
```

`--rate`, `--freq`, `--serial` and `--label` pick the radio and the conditions (a figure holds for the rate it was measured at),
and `--repeat` the number of runs. Each prints the figure, how far the runs differ, and the line for `frontends.json`.

`latency tx` and `latency loopback` **transmit** a short burst, and need the receiver to hear the transmitter: a cable with
an attenuator, or an antenna beside another. Choose a frequency you may transmit on (in the US, a licence-free band such as
902-928 MHz), and keep `--tx-gain` low (0.1 of the range by default). `latency tx` needs a radio with a clock to see the burst
by, so it measures what a start by the computer's clock does on that radio; for one without a clock the figure has to be measured
some other way (a second receiver on the radio's clock, or a scope) and written in by hand.

## Keeping it

```
pysdrlib calibrate latency rx hackrf --save /etc/pysdrlib/frontends.json
```

`--save` merges `rx_start_latency` or `tx_start_latency` (seconds) into the file's entry for the radio, matched by driver and
serial, and makes the entry if there is none. A server started with `--frontends` applies it when it opens the radio
(`set_start_latency(rx=, tx=)`); a program that opens a radio itself calls that once:

```python
sdr = pysdrlib.open("hackrf")
sdr.set_start_latency(rx=0.0012, tx=-0.0004)
sdr.start_rx_at(time.time() + 1.0)
```

From Python, `pysdrlib.frontends.save(path, sdr, ppm=-1.3, level=[point], gain_table=[point], lo=9.75e9)` puts what a program measured
in the same entry (a point with the same frequency and gain replaces the old one; JSON files only). A server reads the file when it starts.

`sdr.rx_start_latency` and `sdr.tx_start_latency` say what is in effect. The value `tx` finds can be negative: a radio that sends
before the queue is released. See [Antennas and converters](frontends.md) for the file, and
[Controls](controls.md#sensors-and-the-radios-clock) for the clock.
