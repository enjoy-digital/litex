# SPDX-License-Identifier: BSD-2-Clause

"""IEC 60958 consumer S/PDIF transmitter for stereo PCM."""

from functools import reduce
from operator import xor

from migen import Array, Cat, Constant, If, Mux, Signal

from litex.gen import LiteXModule
from litex.soc.interconnect import stream

# S/PDIF -------------------------------------------------------------------------------------------

# Example inside a LiteXModule with an audio clock domain and a one-bit spdif resource.
# The clock generator supplies 12.288 MHz to the audio domain (256 * 48 kHz).
#
# from litex.soc.cores.audio import PCM, SPDIFTransmitter
#
# self.pcm = PCM(sample_width=16)
# self.spdif_tx = SPDIFTransmitter(sample_rate=48_000)
# self.comb += [
#     self.pcm.playback.connect(self.spdif_tx.sink),
#     platform.request("spdif").eq(self.spdif_tx.output),
# ]


class SPDIFTransmitter(LiteXModule):
    """Transmit signed 16-bit stereo PCM with a clock at 256 times the sample rate.

    The stream layout matches the LiteX PCM playback endpoint, with left in the
    low halfword. ``output`` carries the serial S/PDIF signal and sends valid
    digital silence on stream underflow.

    The clock domain defaults to ``audio``, matching PCM. Set ``clock_domain``
    to use a different domain clocked at the same rate.
    """

    def __init__(self, sample_rate=48000, clock_domain="audio"):
        frequency_codes = {32000: 3, 44100: 0, 48000: 2}
        if sample_rate not in frequency_codes:
            raise ValueError("S/PDIF supports 32, 44.1 and 48 kHz PCM")

        self.sink = sink = stream.Endpoint([("sample", 32)])
        self.output = output = Signal()

        # # #

        # Consumer linear PCM. Channel-status bit 2 set signals no copy protection.
        # The word-length code specifies 16 sample bits in the 20-bit range.
        status_bits = 0x04 | (frequency_codes[sample_rate] << 24) | (0x02 << 32)
        frame = Signal(max=192)
        status = Signal()
        self.comb += status.eq(Array(Constant((status_bits >> i) & 1) for i in range(192))[frame])

        phase = Signal()
        symbol = Signal(7)
        slot = symbol[:6]
        right = symbol[6]
        preamble = Signal(8)
        invert = Signal()
        right_sample = Signal(16)
        sample = Signal(16)
        payload = Signal(28)

        # Preamble bit patterns for a preceding output level of zero, LSB first.
        self.comb += [
            preamble.eq(Mux(right, 0x27, Mux(frame == 0, 0x17, 0x47))),
            sink.ready.eq(phase & (symbol == 0)),
            sample.eq(Mux(right, right_sample, Mux(sink.valid, sink.sample[:16], 0))),
        ]
        preamble_bit = Array(preamble[i] for i in range(8))[slot[:3]]
        parity = reduce(xor, (sample[i] for i in range(16)), status)

        tx_sync = getattr(self.sync, clock_domain)
        tx_sync += [
            phase.eq(~phase),
            If(phase,
                symbol.eq(symbol + 1),
                If(symbol == 127, frame.eq(Mux(frame == 191, 0, frame + 1))),
                If(symbol == 0, right_sample.eq(Mux(sink.valid, sink.sample[16:], 0))),
                If(slot == 0,
                    invert.eq(output),
                    # Slots 4–11 are zero. Slots 12–27 hold the sample.
                    payload.eq(Cat(Constant(0, 8), sample, Constant(0, 2), status, parity)),
                ),
                If(slot < 8,
                    output.eq(preamble_bit ^ Mux(slot == 0, output, invert)),
                ).Elif(~slot[0],
                    output.eq(~output),
                ).Else(
                    output.eq(output ^ payload[0]),
                    payload.eq(payload >> 1),
                ),
            ),
        ]
