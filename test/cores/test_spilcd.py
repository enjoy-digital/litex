#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest
import functools
from unittest import mock

from migen import *

from litex.gen import *

from litex.soc.cores.spi import SPIMaster
from litex.soc.cores.spilcd import SPILCD, get_st7789_init_sequence


class _Pads:
    def __init__(self):
        self.clk       = Signal()
        self.mosi      = Signal()
        self.miso      = Signal()
        self.cs_n      = Signal()
        self.dc        = Signal()
        self.rst_n     = Signal()
        self.backlight = Signal()


def _sample(pads, bits, cycles):
    """Sample MOSI on the SPI Clk rising edges, as done by the panel."""
    clk_d = 0
    for _ in range(cycles):
        clk = (yield pads.clk)
        if clk and not clk_d and not (yield pads.cs_n):
            bits.append((yield pads.mosi))
        clk_d = clk
        yield


class _DUT(LiteXModule):
    def __init__(self, with_pixel_stream=False):
        self.spilcd = SPILCD(_Pads(), sys_clk_freq=50e6, with_pixel_stream=with_pixel_stream)


class TestSPILCD(unittest.TestCase):
    def test_control_signals_present(self):
        dut = _DUT()
        dut.get_fragment()
        self.assertTrue(hasattr(dut.spilcd, "spi"))
        self.assertTrue(hasattr(dut.spilcd, "control"))

    def test_common_init_sequence(self):
        sequence = get_st7789_init_sequence()
        self.assertTrue(sequence)
        self.assertTrue(all(len(entry) == 2 for entry in sequence))

    def test_pixel_stream_endpoint(self):
        dut = _DUT(with_pixel_stream=True)
        dut.get_fragment()
        self.assertTrue(hasattr(dut.spilcd, "sink"))
        self.assertTrue(hasattr(dut.spilcd, "pixel_enable"))

    def test_spi_pads(self):
        # Control/Status SPI Master transfers have to reach the pads, with/without pixel stream.
        for with_pixel_stream in [False, True]:
            with self.subTest(with_pixel_stream=with_pixel_stream):
                pads = _Pads()
                bits = []

                def generator():
                    yield dut.spi.mosi.eq(0xa5)
                    yield dut.spi.length.eq(8)
                    yield dut.spi.start.eq(1)
                    yield
                    yield dut.spi.start.eq(0)
                    yield from _sample(pads, bits, 200)

                # Drive the SPI Master directly (without its CSRs).
                with mock.patch("litex.soc.cores.spilcd.SPIMaster", functools.partial(SPIMaster, with_csr=False)):
                    dut = SPILCD(pads, sys_clk_freq=50e6, spi_clk_freq=5e6, with_pixel_stream=with_pixel_stream)
                run_simulation(dut, generator())
                self.assertEqual(bits, [(0xa5 >> (7 - i)) & 1 for i in range(8)])

    def test_pixel_stream(self):
        pixels = [0xa5c3, 0x8001, 0x7ffe]
        for spi_clk_freq in [25e6, 20e6, 5e6]:
            with self.subTest(spi_clk_freq=spi_clk_freq):
                pads = _Pads()
                dut  = SPILCD(pads, sys_clk_freq=50e6, spi_clk_freq=spi_clk_freq, with_pixel_stream=True)
                bits = []

                def generator():
                    yield dut.pixel_enable.storage.eq(1)
                    for pixel in pixels:
                        yield dut.sink.valid.eq(1)
                        yield dut.sink.data.eq(pixel)
                        yield
                        while not (yield dut.sink.ready):
                            yield
                    yield dut.sink.valid.eq(0)

                run_simulation(dut, [generator(), _sample(pads, bits, 1000)])
                self.assertEqual(bits, [(pixel >> (15 - i)) & 1 for pixel in pixels for i in range(16)])


if __name__ == "__main__":
    unittest.main()
