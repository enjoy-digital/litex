#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from migen import *
from migen.sim import run_simulation

from litex.gen import *

from litex.soc.cores.i2saudio import I2SAudio


class _Pads:
    def __init__(self, with_din=False):
        self.bclk = Signal()
        self.lrck = Signal()
        self.dout = Signal()
        if with_din:
            self.din = Signal()


class _DUT(LiteXModule):
    def __init__(self, with_din=False):
        self.i2s = I2SAudio(_Pads(with_din), sys_clk_freq=100e6, sample_rate=48000, data_width=16, bits_per_channel=16)


class TestI2SAudio(unittest.TestCase):
    def test_clock_generation(self):
        dut = _DUT()

        def generator():
            for _ in range(2000):
                yield
            # After enough cycles BCLK and LRCLK must have toggled.
            self.assertNotEqual((yield dut.i2s.pads.lrck), 0)

        run_simulation(dut, generator(), clocks={"sys": 10})

    def test_rx_endpoint(self):
        dut = _DUT(with_din=True)
        dut.get_fragment()
        self.assertTrue(hasattr(dut.i2s, "source"))

    def test_samples(self):
        # Decode the I2S signals as a CODEC would do and loop them back to the receiver.
        samples = [0x1234_abcd, 0x8001_7ffe, 0xffff_0000, 0x0000_ffff, 0x5a5a_c3c3]
        for bits_per_channel in [16, 24, 32]:
            with self.subTest(bits_per_channel=bits_per_channel):
                pads = _Pads(with_din=True)
                dut  = I2SAudio(pads,
                    sys_clk_freq     = 48000*2*bits_per_channel*8, # BCLK = Sys-Clk/8.
                    data_width       = 16,
                    bits_per_channel = bits_per_channel,
                )
                dut.comb += pads.din.eq(pads.dout)
                tx_datas = []
                rx_datas = []

                def generator():
                    # Let the CODEC synchronize on LRCK.
                    for _ in range(2*2*bits_per_channel*8):
                        yield
                    for sample in samples:
                        yield dut.sink.valid.eq(1)
                        yield dut.sink.data.eq(sample)
                        yield
                        while not (yield dut.sink.ready):
                            yield
                    yield dut.sink.valid.eq(0)
                    for _ in range(3*2*bits_per_channel*8):
                        yield

                @passive
                def codec():
                    bclk_d, lrck_d, bits = 0, None, None
                    channels = []
                    while True:
                        bclk = (yield pads.bclk)
                        if bclk and not bclk_d:
                            lrck = (yield pads.lrck)
                            dout = (yield pads.dout)
                            if bits is not None:
                                bits.append(dout)
                            if lrck_d is not None and lrck != lrck_d:
                                # The bit sampled with the new LRCK is the last of the previous channel.
                                if bits is not None:
                                    self.assertEqual(len(bits), bits_per_channel)
                                    channels.append((lrck_d, int("".join(map(str, bits[:16])), 2)))
                                    self.assertEqual(sum(bits[16:]), 0)
                                bits = []
                            lrck_d = lrck
                            while channels and channels[0][0] != 0:
                                channels.pop(0)
                            if len(channels) >= 2:
                                tx_datas.append((channels[0][1] << 16) | channels[1][1])
                                channels = channels[2:]
                        bclk_d = bclk
                        yield

                @passive
                def receiver():
                    yield dut.source.ready.eq(1)
                    while True:
                        if (yield dut.source.valid):
                            rx_datas.append((yield dut.source.data))
                        yield

                run_simulation(dut, [generator(), codec(), receiver()])
                # Each sample is sent once, silence is sent without samples.
                for datas in [tx_datas, rx_datas]:
                    while datas and datas[0] == 0:
                        datas.pop(0)
                    while datas and datas[-1] == 0:
                        datas.pop()
                    self.assertEqual(datas, samples)

    def test_bits_per_channel_check(self):
        with self.assertRaises(ValueError):
            I2SAudio(_Pads(), sys_clk_freq=100e6, data_width=24, bits_per_channel=16)


if __name__ == "__main__":
    unittest.main()
