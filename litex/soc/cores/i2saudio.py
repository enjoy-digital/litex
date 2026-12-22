#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

from migen import *
from migen.genlib.cdc import MultiReg

from litex.gen import *

from litex.soc.interconnect import stream
from litex.soc.interconnect.csr import *

# I2S Audio ---------------------------------------------------------------------------------------

class I2SAudio(LiteXModule):
    """Simple I2S transmitter/receiver.

    Generates BCLK/LRCLK from the system clock, serializes stereo samples from a LiteX stream
    endpoint (``sink``) and, when the pads have a ``din``, deserializes the received ones to another
    (``source``).

    Samples are ``Cat(right, left)`` words (left channel in the MSBs), one per LRCLK period. The
    format is standard I2S: left channel first with LRCLK low, MSB first and delayed by one BCLK
    from the LRCLK edges, signals updated on BCLK falling edges and sampled on rising edges. When
    ``bits_per_channel`` is larger than ``data_width``, samples are left-justified in their slot.

    Silence is sent when no sample is available on ``sink`` and received samples are dropped when
    ``source`` is not ready.
    """
    def __init__(self, pads, sys_clk_freq, sample_rate=48000, data_width=16, bits_per_channel=None, with_csr=True):
        if bits_per_channel is None:
            bits_per_channel = data_width
        if bits_per_channel < data_width:
            raise ValueError("I2SAudio bits_per_channel must be greater than or equal to data_width.")

        self.pads = pads
        self.sink = sink = stream.Endpoint([("data", data_width*2)])
        if with_csr:
            self.enable = CSRStorage(reset=1)
            enabled = self.enable.storage
        else:
            enabled = 1

        # # #

        bits_per_frame = 2*bits_per_channel
        padding        = bits_per_channel - data_width

        # Clocking.
        # ---------
        bclk_divider = max(2, int(round(sys_clk_freq / (sample_rate * bits_per_frame))))

        bclk_counter = Signal(max=max(2, bclk_divider//2))
        bclk         = Signal()
        bclk_tick    = Signal()
        bclk_rise    = Signal()
        bclk_fall    = Signal()
        lrck         = Signal()
        bit_counter  = Signal(max=bits_per_frame) # Current BCLK period in the frame.

        self.sync += [
            If(bclk_counter == (bclk_divider//2 - 1),
                bclk_counter.eq(0),
                bclk_tick.eq(1),
            ).Else(
                bclk_counter.eq(bclk_counter + 1),
                bclk_tick.eq(0),
            )
        ]
        self.comb += [
            bclk_rise.eq(bclk_tick & ~bclk),
            bclk_fall.eq(bclk_tick &  bclk),
        ]
        self.sync += If(bclk_tick, bclk.eq(~bclk))

        self.sync += If(bclk_fall,
            If(bit_counter == (bits_per_frame - 1),
                bit_counter.eq(0),
                lrck.eq(0),
            ).Else(
                bit_counter.eq(bit_counter + 1),
                If(bit_counter == (bits_per_channel - 1),
                    lrck.eq(1),
                )
            )
        )

        if hasattr(pads, "bclk"):
            self.comb += pads.bclk.eq(bclk & enabled)
        if hasattr(pads, "lrck"):
            self.comb += pads.lrck.eq(lrck & enabled)

        # Transmit path.
        # --------------
        tx_shift = Signal(bits_per_frame)
        tx_load  = Signal()

        # Load on the falling edge starting the second BCLK period of the frame (one BCLK delay).
        self.comb += [
            tx_load.eq(bclk_fall & (bit_counter == 0)),
            sink.ready.eq(tx_load),
            pads.dout.eq(tx_shift[-1] & enabled),
        ]
        self.sync += [
            If(bclk_fall,
                tx_shift.eq(Cat(Signal(), tx_shift[:-1])),
            ),
            If(tx_load,
                tx_shift.eq(0),
                If(sink.valid,
                    tx_shift.eq(Cat(
                        Signal(padding), sink.data[:data_width],
                        Signal(padding), sink.data[data_width:],
                    ) if padding else sink.data),
                )
            ),
        ]

        # Receive path.
        # -------------
        if hasattr(pads, "din"):
            self.source = source = stream.Endpoint([("data", data_width*2)])

            din      = Signal()
            rx_shift = Signal(bits_per_frame)
            rx_frame = Signal(bits_per_frame)
            rx_sync  = Signal() # Set when capturing from the beginning of a frame.

            self.specials += MultiReg(pads.din, din)
            self.comb += rx_frame.eq(Cat(din, rx_shift[:-1]))
            self.sync += [
                If(source.ready,
                    source.valid.eq(0),
                ),
                If(bclk_rise,
                    rx_shift.eq(rx_frame),
                    # The last bit is received in the first BCLK period of the next frame.
                    If(bit_counter == 0,
                        rx_sync.eq(1),
                        If(rx_sync & (~source.valid | source.ready),
                            source.valid.eq(1),
                            source.data.eq(Cat(
                                rx_frame[padding:padding + data_width],
                                rx_frame[bits_per_channel + padding:],
                            )),
                        )
                    ),
                ),
            ]
            if with_csr:
                self.sync += If(~enabled, rx_sync.eq(0))
