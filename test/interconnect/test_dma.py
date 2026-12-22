#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from migen import *

from litex.gen import *

from litex.soc.interconnect import wishbone
from litex.soc.interconnect import stream
from litex.soc.cores.dma import WishboneDMAReader, WishboneDMAWriter


# Helpers ------------------------------------------------------------------------------------------

def make_bus(bursting=False):
    return wishbone.Interface(data_width=32, address_width=32, addressing="word", bursting=bursting)


def burst_ctis(length):
    assert length >= 1
    return [wishbone.CTI_BURST_INCREMENTING]*(length - 1) + [wishbone.CTI_BURST_END]


def reverse32(v):
    return int.from_bytes(v.to_bytes(4, byteorder="little"), byteorder="big")


@passive
def wb_read_slave(bus, mem, bus_cycles=None):
    """Passive Wishbone read slave answering with mem[adr] (word-addressed).

    Handles back-to-back beats (stb held high across multiple addresses) by pulsing ack for
    exactly one cycle per beat.
    """
    while True:
        yield bus.ack.eq(0)
        yield
        if (yield bus.cyc) and (yield bus.stb) and not (yield bus.we):
            adr = (yield bus.adr) & (len(mem) - 1)
            if bus_cycles is not None:
                bus_cycles.append((adr, (yield bus.cti), (yield bus.bte)))
            yield bus.dat_r.eq(mem[adr])
            yield bus.ack.eq(1)
            yield


@passive
def wb_write_slave(bus, captures, bus_cycles=None):
    """Passive Wishbone write slave appending (adr, dat) on every accepted write beat."""
    while True:
        yield bus.ack.eq(0)
        yield
        if (yield bus.cyc) and (yield bus.stb) and (yield bus.we):
            adr = (yield bus.adr)
            captures.append((adr, (yield bus.dat_w)))
            if bus_cycles is not None:
                bus_cycles.append((adr, (yield bus.cti), (yield bus.bte)))
            yield bus.ack.eq(1)
            yield


# DMA Reader ---------------------------------------------------------------------------------------

class _ReaderDUT(LiteXModule):
    def __init__(self, bus_bursting=False, dma_bursting=None, endianness="big", with_byteswap=None):
        self.bus = make_bus(bursting=bus_bursting)
        self.dma = WishboneDMAReader(
            bus           = self.bus,
            endianness    = endianness,
            bursting      = dma_bursting,
            with_byteswap = with_byteswap,
        )
        self.dma.add_ctrl()


class _ReaderToBytesDUT(LiteXModule):
    def __init__(self, endianness):
        self.bus = make_bus()
        self.dma = WishboneDMAReader(bus=self.bus, endianness=endianness)
        self.dma.add_ctrl()
        self.converter = stream.Converter(32, 8, reverse=True)
        self.comb += self.dma.source.connect(self.converter.sink)


class TestDMAReader(unittest.TestCase):
    def test_reads_sequence(self):
        mem    = [0xdeadbeef, 0xcafebabe, 0x12345678, 0xfeedc0de,
                  0xa5a5a5a5, 0x5a5a5a5a, 0x0f0f0f0f, 0xf0f0f0f0]
        dut     = _ReaderDUT()
        outputs = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(len(mem)*4)  # bytes
            yield dut.dma.loop.eq(0)
            yield dut.dma.source.ready.eq(1)
            yield dut.dma.enable.eq(1)

            timeout = 0
            while len(outputs) < len(mem):
                if (yield dut.dma.source.valid) and (yield dut.dma.source.ready):
                    outputs.append((yield dut.dma.source.data))
                yield
                timeout += 1
                self.assertLess(timeout, 10_000, "DMA reader stalled")

            # Wait for FSM to reach DONE.
            timeout = 0
            while not (yield dut.dma.done):
                yield
                timeout += 1
                self.assertLess(timeout, 200, "DMA reader never signalled done")

        run_simulation(dut, [driver(dut), wb_read_slave(dut.bus, mem)])
        self.assertEqual(outputs, mem)

    def test_default_reader_byte_stream_order(self):
        mem = [0xcafef00d]
        for endianness in ["little", "big"]:
            dut     = _ReaderToBytesDUT(endianness=endianness)
            outputs = []

            def driver(dut):
                yield dut.dma.base.eq(0)
                yield dut.dma.length.eq(4)
                yield dut.converter.source.ready.eq(1)
                yield dut.dma.enable.eq(1)

                timeout = 0
                while len(outputs) < 4:
                    if (yield dut.converter.source.valid) and (yield dut.converter.source.ready):
                        outputs.append((yield dut.converter.source.data))
                    yield
                    timeout += 1
                    self.assertLess(timeout, 10_000)

            run_simulation(dut, [driver(dut), wb_read_slave(dut.bus, mem)])
            self.assertEqual(outputs, list(mem[0].to_bytes(4, byteorder=endianness)))

    def test_reads_from_nonzero_base(self):
        mem = [i*0x11111111 & 0xffffffff for i in range(16)]
        dut = _ReaderDUT()
        outputs = []

        def driver(dut):
            # Start at word 4, read 4 words.
            yield dut.dma.base.eq(4*4)
            yield dut.dma.length.eq(4*4)
            yield dut.dma.source.ready.eq(1)
            yield dut.dma.enable.eq(1)
            timeout = 0
            while len(outputs) < 4:
                if (yield dut.dma.source.valid) and (yield dut.dma.source.ready):
                    outputs.append((yield dut.dma.source.data))
                yield
                timeout += 1
                self.assertLess(timeout, 10_000)

        run_simulation(dut, [driver(dut), wb_read_slave(dut.bus, mem)])
        self.assertEqual(outputs, mem[4:8])

    def test_reads_burst_when_bus_supports_bursting(self):
        mem        = [0x10000000 + i for i in range(4)]
        dut        = _ReaderDUT(bus_bursting=True)
        outputs    = []
        bus_cycles = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(len(mem)*4)
            yield dut.dma.source.ready.eq(1)
            yield dut.dma.enable.eq(1)

            timeout = 0
            while len(outputs) < len(mem):
                if (yield dut.dma.source.valid) and (yield dut.dma.source.ready):
                    outputs.append((yield dut.dma.source.data))
                yield
                timeout += 1
                self.assertLess(timeout, 10_000)

        run_simulation(dut, [driver(dut), wb_read_slave(dut.bus, mem, bus_cycles)])
        self.assertEqual(outputs, mem)
        self.assertEqual([cti for _, cti, _ in bus_cycles], burst_ctis(len(mem)))
        self.assertEqual([bte for _, _, bte in bus_cycles], [0]*len(mem))

    def test_reads_classic_when_bursting_forced_off(self):
        mem        = [0x20000000 + i for i in range(4)]
        dut        = _ReaderDUT(bus_bursting=True, dma_bursting=False)
        outputs    = []
        bus_cycles = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(len(mem)*4)
            yield dut.dma.source.ready.eq(1)
            yield dut.dma.enable.eq(1)

            timeout = 0
            while len(outputs) < len(mem):
                if (yield dut.dma.source.valid) and (yield dut.dma.source.ready):
                    outputs.append((yield dut.dma.source.data))
                yield
                timeout += 1
                self.assertLess(timeout, 10_000)

        run_simulation(dut, [driver(dut), wb_read_slave(dut.bus, mem, bus_cycles)])
        self.assertEqual(outputs, mem)
        self.assertEqual([cti for _, cti, _ in bus_cycles], [wishbone.CTI_BURST_NONE]*len(mem))

    def test_little_endian_reads_byteswapped_word(self):
        mem     = [0xcafef00d]
        dut     = _ReaderDUT(endianness="little")
        outputs = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(4)
            yield dut.dma.source.ready.eq(1)
            yield dut.dma.enable.eq(1)

            timeout = 0
            while len(outputs) < 1:
                if (yield dut.dma.source.valid) and (yield dut.dma.source.ready):
                    outputs.append((yield dut.dma.source.data))
                yield
                timeout += 1
                self.assertLess(timeout, 10_000)

        run_simulation(dut, [driver(dut), wb_read_slave(dut.bus, mem)])
        self.assertEqual(outputs, [reverse32(mem[0])])

    def test_explicit_no_byteswap_reads_raw_word(self):
        mem     = [0xcafef00d]
        dut     = _ReaderDUT(endianness="little", with_byteswap=False)
        outputs = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(4)
            yield dut.dma.source.ready.eq(1)
            yield dut.dma.enable.eq(1)

            timeout = 0
            while len(outputs) < 1:
                if (yield dut.dma.source.valid) and (yield dut.dma.source.ready):
                    outputs.append((yield dut.dma.source.data))
                yield
                timeout += 1
                self.assertLess(timeout, 10_000)

        run_simulation(dut, [driver(dut), wb_read_slave(dut.bus, mem)])
        self.assertEqual(outputs, mem)


# DMA Writer ---------------------------------------------------------------------------------------

class _WriterDUT(LiteXModule):
    def __init__(self, bus_bursting=False, dma_bursting=None, endianness="big", with_byteswap=None):
        self.bus = make_bus(bursting=bus_bursting)
        self.dma = WishboneDMAWriter(
            bus           = self.bus,
            endianness    = endianness,
            bursting      = dma_bursting,
            with_byteswap = with_byteswap,
        )
        self.dma.add_ctrl()


class _BytesToWriterDUT(LiteXModule):
    def __init__(self, endianness):
        self.bus = make_bus()
        self.dma = WishboneDMAWriter(bus=self.bus, endianness=endianness)
        self.dma.add_ctrl()
        self.converter = stream.Converter(8, 32, reverse=True)
        self.comb += self.converter.source.connect(self.dma.sink)


class TestDMAWriter(unittest.TestCase):
    def test_writes_sequence(self):
        payload  = [0x11111111, 0x22222222, 0x33333333, 0x44444444, 0xdeadbeef, 0xc0ffee00]
        dut      = _WriterDUT()
        captures = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(len(payload)*4)
            yield dut.dma.loop.eq(0)
            yield dut.dma.enable.eq(1)
            # Let the FSM leave IDLE (where ready_on_idle=1 would swallow our first beat).
            for _ in range(4):
                yield

            # Feed the payload into the DMA sink.
            for word in payload:
                yield dut.dma.sink.data.eq(word)
                yield dut.dma.sink.valid.eq(1)
                yield
                while not (yield dut.dma.sink.ready):
                    yield
                yield dut.dma.sink.valid.eq(0)
                yield

            timeout = 0
            while not (yield dut.dma.done):
                yield
                timeout += 1
                self.assertLess(timeout, 200, "DMA writer never signalled done")

        run_simulation(dut, [driver(dut), wb_write_slave(dut.bus, captures)])
        self.assertEqual([v for _, v in captures], payload)
        self.assertEqual([a for a, _ in captures], list(range(len(payload))))

    def test_default_writer_byte_stream_order(self):
        payload = 0xcafef00d
        for endianness in ["little", "big"]:
            dut      = _BytesToWriterDUT(endianness=endianness)
            captures = []

            def driver(dut):
                yield dut.dma.base.eq(0)
                yield dut.dma.length.eq(4)
                yield dut.dma.enable.eq(1)
                for _ in range(4):
                    yield

                yield dut.converter.sink.valid.eq(1)
                for i, byte in enumerate(payload.to_bytes(4, byteorder=endianness)):
                    yield dut.converter.sink.data.eq(byte)
                    yield dut.converter.sink.last.eq(i == 3)
                    yield
                    while not (yield dut.converter.sink.ready):
                        yield
                yield dut.converter.sink.valid.eq(0)

                timeout = 0
                while not (yield dut.dma.done):
                    yield
                    timeout += 1
                    self.assertLess(timeout, 200)

            run_simulation(dut, [driver(dut), wb_write_slave(dut.bus, captures)])
            self.assertEqual([v for _, v in captures], [payload])

    def test_writes_burst_when_bus_supports_bursting(self):
        payload    = [0x10000000 + i for i in range(4)]
        dut        = _WriterDUT(bus_bursting=True)
        captures   = []
        bus_cycles = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(len(payload)*4)
            yield dut.dma.enable.eq(1)
            for _ in range(4):
                yield

            yield dut.dma.sink.valid.eq(1)
            for word in payload:
                yield dut.dma.sink.data.eq(word)
                yield
                while not (yield dut.dma.sink.ready):
                    yield
            yield dut.dma.sink.valid.eq(0)

            timeout = 0
            while not (yield dut.dma.done):
                yield
                timeout += 1
                self.assertLess(timeout, 200)

        run_simulation(dut, [driver(dut), wb_write_slave(dut.bus, captures, bus_cycles)])
        self.assertEqual([v for _, v in captures], payload)
        self.assertEqual([a for a, _ in captures], list(range(len(payload))))
        self.assertEqual([cti for _, cti, _ in bus_cycles], burst_ctis(len(payload)))
        self.assertEqual([bte for _, _, bte in bus_cycles], [0]*len(payload))

    def test_little_endian_writes_byteswapped_word(self):
        payload  = [0xcafef00d]
        dut      = _WriterDUT(endianness="little")
        captures = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(4)
            yield dut.dma.enable.eq(1)
            for _ in range(4):
                yield

            yield dut.dma.sink.data.eq(payload[0])
            yield dut.dma.sink.valid.eq(1)
            yield
            while not (yield dut.dma.sink.ready):
                yield
            yield dut.dma.sink.valid.eq(0)

            timeout = 0
            while not (yield dut.dma.done):
                yield
                timeout += 1
                self.assertLess(timeout, 200)

        run_simulation(dut, [driver(dut), wb_write_slave(dut.bus, captures)])
        self.assertEqual([v for _, v in captures], [reverse32(payload[0])])

    def test_explicit_no_byteswap_writes_raw_word(self):
        payload  = [0xcafef00d]
        dut      = _WriterDUT(endianness="little", with_byteswap=False)
        captures = []

        def driver(dut):
            yield dut.dma.base.eq(0)
            yield dut.dma.length.eq(4)
            yield dut.dma.enable.eq(1)
            for _ in range(4):
                yield

            yield dut.dma.sink.data.eq(payload[0])
            yield dut.dma.sink.valid.eq(1)
            yield
            while not (yield dut.dma.sink.ready):
                yield
            yield dut.dma.sink.valid.eq(0)

            timeout = 0
            while not (yield dut.dma.done):
                yield
                timeout += 1
                self.assertLess(timeout, 200)

        run_simulation(dut, [driver(dut), wb_write_slave(dut.bus, captures)])
        self.assertEqual([v for _, v in captures], payload)


class TestDMAControl(unittest.TestCase):
    def test_empty_and_misaligned_transfers(self):
        for kind in [WishboneDMAReader, WishboneDMAWriter]:
            for data_width in [8, 16, 32, 64]:
                word_bytes = data_width//8
                cases = [(0, 0, False), (word_bytes, 0, False)]
                for offset in range(1, word_bytes):
                    cases += [(offset, word_bytes, True), (0, offset, True),
                              (0, word_bytes + offset, True)]
                for base, length, error in cases:
                    for loop in [0, 1]:
                        with self.subTest(kind=kind.__name__, width=data_width,
                                          base=base, length=length, loop=loop):
                            bus = wishbone.Interface(data_width=data_width)
                            dut = kind(bus, with_csr=True)

                            def gen():
                                yield dut._base.storage.eq(base)
                                yield dut._length.storage.eq(length)
                                yield dut._loop.storage.eq(loop)
                                yield dut._enable.storage.eq(1)
                                yield bus.ack.eq(1)
                                if kind is WishboneDMAReader:
                                    yield dut.source.ready.eq(1)
                                else:
                                    yield dut.sink.valid.eq(1)
                                for cycle in range(16):
                                    yield
                                    self.assertEqual((yield bus.cyc), 0)
                                    self.assertEqual((yield bus.stb), 0)
                                    if cycle >= 3:
                                        self.assertEqual((yield dut._done.status), 1)
                                        self.assertEqual((yield dut._error.status), error)
                                yield dut._enable.storage.eq(0)
                                for _ in range(3):
                                    yield
                                self.assertEqual((yield dut.done), 0)
                                self.assertEqual((yield dut.error), 0)

                                # Re-arm with a valid, one-word transfer after completion/error.
                                yield dut._base.storage.eq(word_bytes)
                                yield dut._length.storage.eq(word_bytes)
                                yield dut._loop.storage.eq(0)
                                yield dut._enable.storage.eq(1)
                                beats = 0
                                for _ in range(16):
                                    yield
                                    if (yield bus.cyc) and (yield bus.stb):
                                        self.assertEqual((yield bus.adr), 1)
                                        beats += 1
                                self.assertEqual(beats, 1)
                                self.assertEqual((yield dut.done), 1)
                                self.assertEqual((yield dut.error), 0)

                            run_simulation(dut, gen())

    def test_bus_errors_do_not_stall(self):
        # A slave can respond with err only (without ack).
        words = 8
        for kind in [WishboneDMAReader, WishboneDMAWriter]:
            for errors in [[], [3], [words - 1], range(words)]:
                with self.subTest(kind=kind.__name__, errors=list(errors)):
                    bus = wishbone.Interface(data_width=32)
                    dut = kind(bus, with_csr=True)
                    accesses = []

                    @passive
                    def slave():
                        while True:
                            yield bus.ack.eq(0)
                            yield bus.err.eq(0)
                            yield
                            if (yield bus.cyc) and (yield bus.stb):
                                adr = (yield bus.adr)
                                accesses.append(adr)
                                yield (bus.err if adr in errors else bus.ack).eq(1)
                                yield

                    def gen():
                        yield dut._length.storage.eq(4*words)
                        yield dut._enable.storage.eq(1)
                        if kind is WishboneDMAReader:
                            yield dut.source.ready.eq(1)
                        else:
                            yield dut.sink.valid.eq(1)
                        for _ in range(100):
                            yield
                        self.assertEqual(accesses, list(range(words)))
                        self.assertEqual((yield dut._done.status), 1)
                        self.assertEqual((yield dut._error.status), int(len(errors) != 0))
                        # Cleared when disabled.
                        yield dut._enable.storage.eq(0)
                        for _ in range(3):
                            yield
                        self.assertEqual((yield dut._error.status), 0)

                    run_simulation(dut, [gen(), slave()])


if __name__ == "__main__":
    unittest.main()
