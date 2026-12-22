#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import math

from migen import *

from litex.gen import *

from litex.soc.interconnect.csr import *
from litex.soc.interconnect import stream
from litex.soc.cores.spi import SPIMaster

# Common SPI LCD Init Sequences -------------------------------------------------------------------

def get_st7789_init_sequence():
    return [
        (0, 0x01),  # Software reset.
        (0, 0x11),  # Sleep out.
        (0, 0x36), (1, 0x00),  # MADCTL.
        (0, 0x3A), (1, 0x55),  # 16-bit RGB565.
        (0, 0x21),  # Display inversion on.
        (0, 0x29),  # Display on.
    ]

# SPI LCD Control ---------------------------------------------------------------------------------

class SPILCD(LiteXModule):
    """SPI LCD controller with basic panel control signals.

    The core instantiates an SPI master for command/data transfers and exposes
    reset, data/command, and backlight controls. Pixel streaming can be layered
    on top of this control block by board or application-specific modules.
    """
    def __init__(self, pads, sys_clk_freq, spi_clk_freq=20e6, with_pixel_stream=False):
        class _SPIPads:
            pass
        spi_pads = _SPIPads()
        spi_pads.clk  = Signal()
        spi_pads.mosi = Signal()
        spi_pads.miso = Signal()
        spi_pads.cs_n = Signal()

        self.spi = SPIMaster(
            pads         = spi_pads,
            data_width   = 8,
            sys_clk_freq = sys_clk_freq,
            spi_clk_freq = spi_clk_freq,
        )
        self.comb += spi_pads.miso.eq(pads.miso)

        self.control = CSRStorage(fields=[
            CSRField("reset",     size=1, offset=0, description="LCD Reset (active low on rst_n pad)."),
            CSRField("dc",        size=1, offset=1, description="LCD Data/Command selection."),
            CSRField("backlight", size=1, offset=2, description="LCD Backlight Enable."),
        ])

        if hasattr(pads, "rst_n"):
            self.comb += pads.rst_n.eq(~self.control.fields.reset)
        if hasattr(pads, "dc"):
            self.comb += pads.dc.eq(self.control.fields.dc)
        if hasattr(pads, "backlight"):
            self.comb += pads.backlight.eq(self.control.fields.backlight)

        if not with_pixel_stream:
            self.comb += [
                pads.clk.eq( spi_pads.clk),
                pads.mosi.eq(spi_pads.mosi),
                pads.cs_n.eq(spi_pads.cs_n),
            ]
        else:
            self.sink = stream.Endpoint([("data", 16)])
            self.pixel_enable = CSRStorage()
            self.pixel_enabled = self.pixel_enable.storage

            half_period = max(1, math.ceil(sys_clk_freq/(2*spi_clk_freq)))
            clk_counter = Signal(max=max(2, half_period))
            pixel_clk   = Signal()
            pixel_shift = Signal(16)
            pixel_bit   = Signal(max=16)

            self.comb += [
                pads.clk.eq( Mux(self.pixel_enabled, pixel_clk,       spi_pads.clk)),
                pads.mosi.eq(Mux(self.pixel_enabled, pixel_shift[-1], spi_pads.mosi)),
                pads.cs_n.eq(Mux(self.pixel_enabled, 0,               spi_pads.cs_n)),
            ]
            if hasattr(pads, "dc"):
                self.comb += If(self.pixel_enabled, pads.dc.eq(1))

            # Send the pixels MSB first: MOSI is updated on the falling edge of the SPI Clk and
            # sampled by the panel on its rising edge.
            pixel_fsm = FSM(reset_state="IDLE")
            pixel_fsm = ResetInserter()(pixel_fsm)
            self.submodules.pixel_fsm = pixel_fsm
            self.comb += pixel_fsm.reset.eq(~self.pixel_enabled)
            pixel_fsm.act("IDLE",
                NextValue(clk_counter, 0),
                NextValue(pixel_clk,   0),
                NextValue(pixel_bit,   0),
                self.sink.ready.eq(self.pixel_enabled),
                If(self.sink.valid & self.sink.ready,
                    NextValue(pixel_shift, self.sink.data),
                    NextState("SEND"),
                )
            )
            pixel_fsm.act("SEND",
                NextValue(clk_counter, clk_counter + 1),
                If(clk_counter == (half_period - 1),
                    NextValue(clk_counter, 0),
                    NextValue(pixel_clk, ~pixel_clk),
                    If(pixel_clk,
                        NextValue(pixel_shift, Cat(Signal(), pixel_shift[:-1])),
                        NextValue(pixel_bit, pixel_bit + 1),
                        If(pixel_bit == 15,
                            NextState("IDLE"),
                        ),
                    ),
                )
            )
