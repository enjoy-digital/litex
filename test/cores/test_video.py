#
# This file is part of LiteX.
#
# Copyright (c) 2026 LiteX Authors
# SPDX-License-Identifier: BSD-2-Clause

"""Unit tests for LiteX Video components other than VideoTerminal:

- VideoTimingGenerator
- ColorBarsPattern
- VideoGenericPHY (VGA / DVI)
- code_tmds.TMDSEncoder
"""

import unittest

from migen import *

from litex.soc.cores.video import (
    VideoTimingGenerator,
    ColorBarsPattern,
    VideoGenericPHY,
    VideoLCDPHY,
    VideoFrameBuffer,
    video_framebuffer_format_depth,
    video_framebuffer_size,
)
from litex.soc.cores.dma import WishboneDMAReader
from litex.soc.cores.code_tmds import TMDSEncoder, control_tokens
from litex.soc.interconnect import wishbone


# Helpers ------------------------------------------------------------------------------------------

def _run(dut, gens, vcd_name=None, clocks=None):
    if not isinstance(gens, list):
        gens = [gens]
    kwargs = dict(vcd_name=vcd_name)
    if clocks is not None:
        kwargs["clocks"] = clocks
    run_simulation(dut, gens, **kwargs)


# SDR outputs lower to an `InferredSDRIO` submodule which defines its own
# `cd_sdrio` clock domain.  migen's simulator only ticks the clocks listed in
# the `clocks` argument, so tests that instantiate SDROutput-based specials
# must tell the sim about it — otherwise the output register never clocks and
# pad signals stay at their reset value (0).
_SDR_CLOCKS = {"sys": 10, "sdrio": 10}


# A compact synthetic timings dictionary used throughout.  Picked so each line
# and frame fit in a small number of cycles (fast simulation) and so that no
# two events (end-of-HActive, start/end of HSync, end-of-HScan) collide.
SMALL_TIMINGS = {
    "pix_clk"       : 1e6,
    "h_active"      : 8,
    "h_blanking"    : 6,
    "h_sync_offset" : 2,
    "h_sync_width"  : 2,
    "v_active"      : 4,
    "v_blanking"    : 4,
    "v_sync_offset" : 2,
    "v_sync_width"  : 1,
}

# Derived constants for SMALL_TIMINGS.
HRES         = SMALL_TIMINGS["h_active"]
HSYNC_START  = HRES + SMALL_TIMINGS["h_sync_offset"]                               # 10
HSYNC_END    = HSYNC_START + SMALL_TIMINGS["h_sync_width"]                         # 12
HSCAN        = HRES + SMALL_TIMINGS["h_blanking"] - 1                              # 13
HTOTAL       = HSCAN + 1                                                           # 14

VRES         = SMALL_TIMINGS["v_active"]
VSYNC_START  = VRES + SMALL_TIMINGS["v_sync_offset"]                               # 6
VSYNC_END    = VSYNC_START + SMALL_TIMINGS["v_sync_width"]                         # 7
VSCAN        = VRES + SMALL_TIMINGS["v_blanking"] - 1                              # 7
VTOTAL       = VSCAN + 1                                                           # 8


# Video FrameBuffer --------------------------------------------------------------------------------

class TestVideoFrameBufferHelpers(unittest.TestCase):
    def test_format_depths_match_video_pixel_formats(self):
        self.assertEqual(video_framebuffer_format_depth("rgb888"), 32)
        self.assertEqual(video_framebuffer_format_depth("rgb565"), 16)
        self.assertEqual(video_framebuffer_format_depth("rgb332"),  8)
        self.assertEqual(video_framebuffer_format_depth("mono8"),   8)
        self.assertEqual(video_framebuffer_format_depth("mono1"),   1)

    def test_size_uses_byte_rounded_line_stride(self):
        self.assertEqual(video_framebuffer_size(640, 480, "rgb888"), 640*480*4)
        self.assertEqual(video_framebuffer_size(640, 480, "rgb565"), 640*480*2)
        self.assertEqual(video_framebuffer_size(13,    2, "mono1"),  2*2)

    def test_wishbone_port_uses_wishbone_dma_reader(self):
        port = wishbone.Interface(data_width=32)

        framebuffer = VideoFrameBuffer(port, hres=8, vres=4, fifo_depth=64)

        self.assertIsInstance(framebuffer.dma, WishboneDMAReader)
        self.assertIs(framebuffer.dma.bus, port)

    def test_fifo_depth_is_rounded_up_to_one_port_word(self):
        framebuffer = VideoFrameBuffer(
            wishbone.Interface(data_width=64),
            hres       = 1,
            vres       = 1,
            fifo_depth = 1,
        )

        self.assertEqual(framebuffer.dma.fifo.depth, 1)

    def test_fifo_depth_must_be_positive(self):
        for fifo_depth in [0, -1, None, True]:
            with self.subTest(fifo_depth=fifo_depth):
                with self.assertRaisesRegex(ValueError, "positive integer"):
                    VideoFrameBuffer(
                        wishbone.Interface(data_width=32),
                        hres       = 1,
                        vres       = 1,
                        fifo_depth = fifo_depth,
                    )

    def test_unsupported_dma_port_is_rejected(self):
        with self.assertRaisesRegex(TypeError, "Wishbone or LiteDRAM"):
            VideoFrameBuffer(object(), hres=1, vres=1, fifo_depth=4)

    def test_dma_port_must_be_readable(self):
        with self.assertRaisesRegex(ValueError, "read access"):
            VideoFrameBuffer(
                wishbone.Interface(data_width=32, mode="w"),
                hres       = 1,
                vres       = 1,
                fifo_depth = 4,
            )


class TestVideoFrameBufferData(unittest.TestCase):
    def test_final_pixel_is_held_under_backpressure(self):
        for clock_domain in ["sys", "video"]:
            with self.subTest(clock_domain=clock_domain):
                class DUT(Module):
                    def __init__(self):
                        bus = wishbone.Interface(data_width=32)
                        self.submodules.framebuffer = VideoFrameBuffer(
                            bus, hres=1, vres=1, fifo_depth=16, clock_domain=clock_domain)
                        self.comb += [bus.ack.eq(bus.cyc & bus.stb), bus.dat_r.eq(0x00332211)]
                dut = DUT()
                fb = dut.framebuffer

                def gen():
                    yield fb.dma._enable.storage.eq(1)
                    yield fb.vtg_sink.valid.eq(1)
                    yield fb.vtg_sink.de.eq(1)
                    yield fb.vtg_sink.last.eq(1)
                    yield fb.source.ready.eq(0)
                    # Startup discard must not depend on downstream ready, either.
                    for frame in range(3):
                        for _ in range(100):
                            yield
                            if (yield fb.source.valid):
                                break
                        else:
                            self.fail("Framebuffer did not produce a pixel.")
                        for _ in range(8):
                            self.assertEqual((yield fb.source.valid), 1)
                            self.assertEqual((yield fb.source.de), 1)
                            self.assertEqual(((yield fb.source.r), (yield fb.source.g),
                                              (yield fb.source.b)), (0x11, 0x22, 0x33))
                            self.assertEqual((yield fb.underflow), 0)
                            yield
                        yield fb.source.ready.eq(1)
                        yield
                        yield fb.source.ready.eq(0)
                        yield

                run_simulation(dut, {clock_domain: gen()}, clocks={"sys": 10, "video": 14})

    def test_underflow_only_reports_requested_visible_pixels(self):
        class DUT(Module):
            def __init__(self):
                bus = wishbone.Interface(data_width=32)
                self.memory_enable = Signal(reset=1)
                self.submodules.framebuffer = VideoFrameBuffer(bus, hres=1, vres=1, fifo_depth=4)
                self.comb += bus.ack.eq(bus.cyc & bus.stb & self.memory_enable)
        dut = DUT()
        fb = dut.framebuffer

        def gen():
            yield fb.vtg_sink.valid.eq(1)
            yield fb.vtg_sink.de.eq(1)
            yield fb.vtg_sink.last.eq(1)
            yield fb.source.ready.eq(1)
            for _ in range(8):
                yield
                self.assertEqual((yield fb.underflow), 0)  # Disabled.
            yield fb.dma._enable.storage.eq(1)
            for _ in range(40):
                yield
            yield dut.memory_enable.eq(0)
            for _ in range(40):
                yield
            self.assertEqual((yield fb.underflow), 1)
            for control in [fb.vtg_sink.de, fb.vtg_sink.valid, fb.source.ready]:
                yield control.eq(0)
                yield
                self.assertEqual((yield fb.underflow), 0)
                yield control.eq(1)
                yield
                self.assertEqual((yield fb.underflow), 1)
            yield dut.memory_enable.eq(1)
            for _ in range(40):
                yield
            self.assertEqual((yield fb.underflow), 0)
            yield dut.memory_enable.eq(0)
            yield fb.dma._enable.storage.eq(0)
            for _ in range(10):
                yield
            self.assertEqual((yield fb.underflow), 0)

        run_simulation(dut, gen())

    @staticmethod
    def _timings(hres):
        return {
            "pix_clk"       : 1e6,
            "h_active"      : hres,
            "h_blanking"    : 4,
            "h_sync_offset" : 1,
            "h_sync_width"  : 1,
            "v_active"      : 1,
            "v_blanking"    : 4,
            "v_sync_offset" : 1,
            "v_sync_width"  : 1,
        }

    def _capture_pixels(self, backend, format, hres, words):
        if backend == "wishbone":
            port = wishbone.Interface(data_width=32)
        else:
            from litedram.common import LiteDRAMNativePort
            port = LiteDRAMNativePort(mode="read", address_width=24, data_width=32)

        class DUT(Module):
            def __init__(self):
                self.submodules.vtg = VideoTimingGenerator(
                    default_video_timings=TestVideoFrameBufferData._timings(hres))
                self.submodules.framebuffer = VideoFrameBuffer(
                    port,
                    hres       = hres,
                    vres       = 1,
                    fifo_depth = 16,
                    format     = format,
                )
                self.comb += self.vtg.source.connect(self.framebuffer.vtg_sink)

        dut      = DUT()
        captured = []

        @passive
        def wishbone_memory():
            while True:
                if (yield port.cyc) and (yield port.stb):
                    address = (yield port.adr)
                    yield port.dat_r.eq(words[address % len(words)])
                    yield port.ack.eq(1)
                    yield
                    yield port.ack.eq(0)
                yield

        @passive
        def litedram_memory():
            pending = None
            while True:
                yield port.cmd.ready.eq(pending is None)
                if (yield port.cmd.valid) and (yield port.cmd.ready):
                    pending = words[(yield port.cmd.addr) % len(words)]
                yield port.rdata.valid.eq(pending is not None)
                if pending is not None:
                    yield port.rdata.data.eq(pending)
                    if (yield port.rdata.ready):
                        pending = None
                yield

        def capture():
            yield dut.framebuffer.dma._enable.storage.eq(1)
            yield dut.framebuffer.source.ready.eq(1)
            for _ in range(2000):
                if ((yield dut.framebuffer.source.valid) and
                    (yield dut.framebuffer.source.ready) and
                    (yield dut.framebuffer.source.de)):
                    captured.append((
                        (yield dut.framebuffer.source.r),
                        (yield dut.framebuffer.source.g),
                        (yield dut.framebuffer.source.b),
                    ))
                    if len(captured) == hres:
                        return
                yield
            self.fail("Timed out waiting for framebuffer pixels.")

        memory = wishbone_memory if backend == "wishbone" else litedram_memory
        _run(dut, [memory(), capture()])
        return captured

    def test_pixel_order_matches_across_dma_backends(self):
        mono_bits = 0xa5a55aa5
        cases = [
            ("rgb888", 1, [0x00332211], [(0x11, 0x22, 0x33)]),
            ("rgb565", 2, [0x07e0f800], [(0xf8, 0x00, 0x00), (0x00, 0xfc, 0x00)]),
            ("rgb332", 4, [0xff031ce0], [(0xe0, 0x00, 0x00), (0x00, 0xe0, 0x00),
                                                   (0x00, 0x00, 0xc0), (0xe0, 0xe0, 0xc0)]),
            ("mono8",  4, [0xffaa5511], [(value, value, value) for value in [0x11, 0x55, 0xaa, 0xff]]),
            ("mono1", 32, [mono_bits],  [(0x80, 0x80, 0x80) if (mono_bits >> i) & 1 else (0, 0, 0)
                                         for i in range(32)]),
        ]

        for format, hres, words, expected in cases:
            for backend in ["wishbone", "litedram"]:
                with self.subTest(format=format, backend=backend):
                    self.assertEqual(
                        self._capture_pixels(backend, format, hres, words),
                        expected,
                    )


    def _count_underflows(self, clock_faster_than_sys, hres=64, lines=6):
        """Framebuffer in a video clock domain slower than sys (14ns vs 10ns, like 35MHz vs 50MHz),
        fed by a LiteDRAM port that is never the bottleneck: count the visible pixels requested
        while no data was available."""
        from litedram.common import LiteDRAMNativePort
        port = LiteDRAMNativePort(mode="read", address_width=24, data_width=128)

        timings = dict(TestVideoFrameBufferData._timings(hres))
        timings.update(v_active=lines, h_blanking=8)

        class DUT(Module):
            def __init__(self):
                self.submodules.vtg = ClockDomainsRenamer("video")(
                    VideoTimingGenerator(default_video_timings=timings))
                self.submodules.framebuffer = VideoFrameBuffer(port,
                    hres                  = hres,
                    vres                  = lines,
                    fifo_depth            = 1024,
                    clock_domain          = "video",
                    clock_faster_than_sys = clock_faster_than_sys,
                )
                self.comb += self.vtg.source.connect(self.framebuffer.vtg_sink)

        dut = DUT()
        fb  = dut.framebuffer
        results = {}

        @passive
        def memory():
            # Pipelined memory: accepts a command per cycle, returns data in order.
            pending = []
            while True:
                yield port.cmd.ready.eq(1)
                yield port.rdata.valid.eq(len(pending) > 0)
                yield port.rdata.data.eq(pending[0] if pending else 0)
                yield
                if (yield port.rdata.valid) and (yield port.rdata.ready):
                    pending.pop(0)
                if (yield port.cmd.valid):
                    pending.append(0x00332211)

        def enable():
            yield fb.dma._enable.storage.eq(1)
            for _ in range(10):
                yield

        def check():
            yield fb.source.ready.eq(1)
            underflows, visible, frames = 0, 0, 0
            for _ in range(20000):
                if (yield fb.vtg_sink.valid) and (yield fb.vtg_sink.last) and (yield fb.vtg_sink.ready):
                    frames += 1
                    if frames == 3:
                        break
                if frames >= 1: # Skip the initial (discarded) frame.
                    underflows += (yield fb.underflow)
                    visible    += (yield fb.vtg_sink.valid) & (yield fb.vtg_sink.de)
                yield
            results.update(underflows=underflows, visible=visible, frames=frames)

        run_simulation(dut, {"sys": [memory(), enable()], "video": check()},
            clocks={"sys": 10, "video": 14})
        return results

    def test_no_underflow_when_video_clock_slower_than_sys(self):
        """Pixels converted in sys (video clock slower than sys) must still reach the video
        domain at one pixel per video cycle: no underflow during active video."""
        for clock_faster_than_sys in [False, True]:
            with self.subTest(clock_faster_than_sys=clock_faster_than_sys):
                r = self._count_underflows(clock_faster_than_sys)
                self.assertEqual(r["frames"], 3)
                self.assertGreater(r["visible"], 0)
                self.assertEqual(r["underflows"], 0)


# VideoTimingGenerator -----------------------------------------------------------------------------

class TestVideoTimingGenerator(unittest.TestCase):
    """Verify the counters and output signals produced by the VTG.

    The generator uses `NextValue` inside an FSM, so every output signal
    lags the hcount/vcount that caused its transition by one cycle.  Rather
    than pin down the exact cycle alignment (which is brittle and not what
    downstream users care about), the tests check:

      1. Every (hcount, vcount) slot of a frame is visited exactly once.
      2. The total number of cycles where each of de/hsync/vsync/first/last
         is high matches the expected counts.
    """

    def _capture_frame(self, dut):
        """Drive source.ready high and return a list of per-cycle dicts for one full frame.

        Anchors on the first cycle where hcount==0 and vcount==0 to skip the
        IDLE→RUN transition and any MultiReg settling delay.
        """
        for _ in range(8):
            yield dut.source.ready.eq(1)
            yield
        for _ in range(4 * HTOTAL * VTOTAL):
            h = (yield dut.source.hcount)
            v = (yield dut.source.vcount)
            valid = (yield dut.source.valid)
            if valid and h == 0 and v == 0:
                break
            yield
        else:
            self.fail("VTG never produced (hcount=0, vcount=0)")
        frame = []
        for _ in range(HTOTAL * VTOTAL):
            frame.append({
                "hcount": (yield dut.source.hcount),
                "vcount": (yield dut.source.vcount),
                "de":     (yield dut.source.de),
                "hsync":  (yield dut.source.hsync),
                "vsync":  (yield dut.source.vsync),
                "valid":  (yield dut.source.valid),
                "first":  (yield dut.source.first),
                "last":   (yield dut.source.last),
            })
            yield
        return frame

    def test_counter_progression(self):
        dut = VideoTimingGenerator(default_video_timings=SMALL_TIMINGS)

        def gen(dut):
            frame = yield from self._capture_frame(dut)
            for s in frame:
                self.assertTrue(s["valid"], f"valid dropped at {s}")
            seen = set()
            for s in frame:
                coord = (s["hcount"], s["vcount"])
                self.assertNotIn(coord, seen,
                    f"coordinate {coord} appeared twice in one frame")
                seen.add(coord)
            # Every (hcount, vcount) slot exactly once — one full raster.
            self.assertEqual(len(seen), HTOTAL * VTOTAL)

        _run(dut, gen(dut))

    def test_de_window_size(self):
        """DE must be high for exactly HRES * VRES cycles per frame (the active region)."""
        dut = VideoTimingGenerator(default_video_timings=SMALL_TIMINGS)

        def gen(dut):
            frame = yield from self._capture_frame(dut)
            de_cycles = sum(1 for s in frame if s["de"])
            self.assertEqual(de_cycles, HRES * VRES)

        _run(dut, gen(dut))

    def test_hsync_window_size(self):
        """HSync high for exactly h_sync_width cycles per line, VTOTAL lines per frame."""
        dut = VideoTimingGenerator(default_video_timings=SMALL_TIMINGS)

        def gen(dut):
            frame = yield from self._capture_frame(dut)
            hsync_cycles = sum(1 for s in frame if s["hsync"])
            self.assertEqual(hsync_cycles,
                SMALL_TIMINGS["h_sync_width"] * VTOTAL)

        _run(dut, gen(dut))

    def test_vsync_window_size(self):
        """VSync high for v_sync_width lines (= HTOTAL cycles each)."""
        dut = VideoTimingGenerator(default_video_timings=SMALL_TIMINGS)

        def gen(dut):
            frame = yield from self._capture_frame(dut)
            vsync_cycles = sum(1 for s in frame if s["vsync"])
            self.assertEqual(vsync_cycles,
                SMALL_TIMINGS["v_sync_width"] * HTOTAL)

        _run(dut, gen(dut))

    def test_first_last_pulse_once(self):
        """`first` and `last` must pulse exactly once per frame."""
        dut = VideoTimingGenerator(default_video_timings=SMALL_TIMINGS)

        def gen(dut):
            frame = yield from self._capture_frame(dut)
            first_count = sum(1 for s in frame if s["first"])
            last_count  = sum(1 for s in frame if s["last"])
            self.assertEqual(first_count, 1)
            self.assertEqual(last_count,  1)

        _run(dut, gen(dut))


# ColorBarsPattern ---------------------------------------------------------------------------------

# Expected RGB table — must match `color_bar` in video.py line-for-line.
_EXPECTED_COLOR_BARS = [
    (0xff, 0xff, 0xff),  # 0 white
    (0xff, 0xff, 0x00),  # 1 yellow
    (0x00, 0xff, 0xff),  # 2 cyan
    (0x00, 0xff, 0x00),  # 3 green
    (0xff, 0x00, 0xff),  # 4 purple
    (0xff, 0x00, 0x00),  # 5 red
    (0x00, 0x00, 0xff),  # 6 blue
    (0x00, 0x00, 0x00),  # 7 black
]


class _ColorBarsHarness(Module):
    """Drives a VTG and a ColorBarsPattern end-to-end."""
    def __init__(self, timings):
        self.submodules.vtg  = VideoTimingGenerator(default_video_timings=timings)
        self.submodules.bars = ColorBarsPattern()
        self.comb += self.vtg.source.connect(self.bars.vtg_sink)


class TestColorBarsPattern(unittest.TestCase):
    """ColorBarsPattern splits each active row into 8 equal bars.

    With `h_active = 8` (SMALL_TIMINGS), each bar is 1 pixel wide — so
    consecutive DE pixels on one row should map to consecutive bars 0..7.
    """

    def test_bars_span_active_row(self):
        dut = _ColorBarsHarness(SMALL_TIMINGS)

        def gen(dut):
            yield dut.bars.source.ready.eq(1)
            # Wait long enough to be well into the RUN state and at least one
            # full line deep (the bars FSM needs the first frame's initial
            # cycle to leave IDLE).
            pixels = []
            for _ in range(4 * HTOTAL * VTOTAL):
                valid = (yield dut.bars.source.valid)
                de    = (yield dut.bars.source.de)
                if valid and de:
                    pixels.append((
                        (yield dut.bars.source.r),
                        (yield dut.bars.source.g),
                        (yield dut.bars.source.b),
                    ))
                yield
                if len(pixels) >= HRES * VRES:
                    break
            # We collected at least one full active region; the first row of
            # active pixels should be the 8-bar sequence.
            self.assertGreaterEqual(len(pixels), HRES)
            self.assertEqual(pixels[:HRES], _EXPECTED_COLOR_BARS,
                f"first active row didn't match bar table: {pixels[:HRES]}")

        _run(dut, gen(dut))


# VideoGenericPHY ----------------------------------------------------------------------------------

class _PHYPads:
    """Minimal object-style pads exposing whichever signals a test cares about.

    VideoGenericPHY probes `hasattr(pads, ...)` to decide which outputs to
    drive, so tests pick the subset they want by omitting attributes.
    """
    def __init__(self, cbits=8, pos_sync=True, with_de=True, with_clk=False, with_sync=True):
        self.r = Signal(cbits)
        self.g = Signal(cbits)
        self.b = Signal(cbits)
        if with_de:
            self.de = Signal()
        if with_sync and pos_sync:
            self.hsync = Signal()
            self.vsync = Signal()
        elif with_sync:
            self.hsync_n = Signal()
            self.vsync_n = Signal()
        if with_clk:
            self.clk = Signal()


class _PHYHarness(Module):
    """PHY + synthetic sink.  The PHY always asserts ready on its sink so we
    can ignore back-pressure and simply step pixel values in."""
    def __init__(self, phy_with_sync=True, **pad_kwargs):
        self.pads = _PHYPads(**pad_kwargs)
        # VideoGenericPHY uses `with_clk_ddr_output=True` by default, but the
        # DDROutput lowering pulls in an extra clock domain we don't need — so
        # turn it off when the test provides `clk` explicitly.  When the test
        # omits `clk`, the PHY simply skips the clock output logic.
        self.submodules.phy = VideoGenericPHY(self.pads, with_clk_ddr_output=False, with_sync=phy_with_sync)
        self.sink = self.phy.sink


class TestVideoGenericPHY(unittest.TestCase):
    """VideoGenericPHY is a thin SDR wrapper: every pixel field of the sink
    lands on the matching pad one cycle later (InferredSDRIO adds one flop),
    with r/g/b zeroed when `de` is low and with optional polarity inversion
    on hsync_n / vsync_n pads."""

    def _drive(self, dut, r, g, b, de, hsync, vsync):
        yield dut.sink.valid.eq(1)
        yield dut.sink.r.eq(r)
        yield dut.sink.g.eq(g)
        yield dut.sink.b.eq(b)
        yield dut.sink.de.eq(de)
        yield dut.sink.hsync.eq(hsync)
        yield dut.sink.vsync.eq(vsync)

    def test_positive_sync_and_de_passthrough(self):
        dut = _PHYHarness(pos_sync=True, with_de=True)

        def gen(dut):
            yield from self._drive(dut, r=0xaa, g=0xbb, b=0xcc, de=1, hsync=1, vsync=0)
            yield                              # InferredSDRIO samples on the edge.
            yield                              # Pads now reflect what we drove.
            self.assertEqual((yield dut.pads.r), 0xaa)
            self.assertEqual((yield dut.pads.g), 0xbb)
            self.assertEqual((yield dut.pads.b), 0xcc)
            self.assertEqual((yield dut.pads.de), 1)
            self.assertEqual((yield dut.pads.hsync), 1)
            self.assertEqual((yield dut.pads.vsync), 0)

        _run(dut, gen(dut), clocks=_SDR_CLOCKS)

    def test_lcd_phy_alias(self):
        self.assertTrue(issubclass(VideoLCDPHY, VideoGenericPHY))

    def test_rgb_forced_to_zero_during_blanking(self):
        """The PHY AND-masks r/g/b with `de` so VGA monitors see black during
        blanking even if the upstream data signals happen to be non-zero."""
        dut = _PHYHarness(pos_sync=True, with_de=True)

        def gen(dut):
            yield from self._drive(dut, r=0xff, g=0xff, b=0xff, de=0, hsync=1, vsync=1)
            yield
            yield
            self.assertEqual((yield dut.pads.r),  0x00)
            self.assertEqual((yield dut.pads.g),  0x00)
            self.assertEqual((yield dut.pads.b),  0x00)
            self.assertEqual((yield dut.pads.de), 0)
            # HSync/VSync are NOT masked by DE — they're needed during blanking.
            self.assertEqual((yield dut.pads.hsync), 1)
            self.assertEqual((yield dut.pads.vsync), 1)

        _run(dut, gen(dut), clocks=_SDR_CLOCKS)

    def test_negative_sync_inverts(self):
        """With hsync_n/vsync_n pads the PHY inverts the polarity so an asserted
        sync on the stream lands as a 0 on the pad (active-low)."""
        dut = _PHYHarness(pos_sync=False, with_de=False)

        def gen(dut):
            yield from self._drive(dut, r=0, g=0, b=0, de=1, hsync=1, vsync=0)
            yield
            yield
            self.assertEqual((yield dut.pads.hsync_n), 0)
            self.assertEqual((yield dut.pads.vsync_n), 1)

        _run(dut, gen(dut), clocks=_SDR_CLOCKS)

    def test_de_only_pads_without_sync(self):
        """with_sync=False (ex: LCD panels used in DE mode) supports pads without hsync/vsync: data
        and de are driven, no sync output is created."""
        dut = _PHYHarness(phy_with_sync=False, with_de=True, with_sync=False)
        self.assertFalse(hasattr(dut.pads, "hsync") or hasattr(dut.pads, "vsync"))

        def gen(dut):
            yield from self._drive(dut, r=0x12, g=0x34, b=0x56, de=1, hsync=1, vsync=1)
            yield
            yield
            self.assertEqual((yield dut.pads.r),  0x12)
            self.assertEqual((yield dut.pads.g),  0x34)
            self.assertEqual((yield dut.pads.b),  0x56)
            self.assertEqual((yield dut.pads.de), 1)

        _run(dut, gen(dut), clocks=_SDR_CLOCKS)

    def test_with_sync_false_leaves_sync_pads_undriven(self):
        """with_sync=False doesn't drive the syncs even when their pads exist."""
        dut = _PHYHarness(phy_with_sync=False, pos_sync=True, with_de=True)

        def gen(dut):
            yield from self._drive(dut, r=0x12, g=0x34, b=0x56, de=1, hsync=1, vsync=1)
            yield
            yield
            self.assertEqual((yield dut.pads.de),    1)
            self.assertEqual((yield dut.pads.hsync), 0)
            self.assertEqual((yield dut.pads.vsync), 0)

        _run(dut, gen(dut), clocks=_SDR_CLOCKS)

    def test_missing_sync_pads_raise(self):
        """Missing sync pads are an error unless the syncs are explicitly disabled."""
        with self.assertRaises(ValueError):
            _PHYHarness(with_de=True, with_sync=False)

    def test_with_sync_false_requires_de(self):
        with self.assertRaises(ValueError):
            _PHYHarness(phy_with_sync=False, with_de=False, with_sync=False)

    def test_narrow_channel_takes_msbs(self):
        """When the pad bus is narrower than 8 bits the PHY selects the MSBs
        (cshift = 8 - cbits), throwing away LSBs — standard VGA truncation."""
        dut = _PHYHarness(cbits=4, pos_sync=True, with_de=True)

        def gen(dut):
            # 0xa5 = 0b10100101 — MSB nibble is 0xa, LSB nibble is 0x5.
            yield from self._drive(dut, r=0xa5, g=0x5a, b=0x0f, de=1, hsync=0, vsync=0)
            yield
            yield
            self.assertEqual((yield dut.pads.r), 0xa)  # top nibble of 0xa5
            self.assertEqual((yield dut.pads.g), 0x5)  # top nibble of 0x5a
            self.assertEqual((yield dut.pads.b), 0x0)  # top nibble of 0x0f

        _run(dut, gen(dut), clocks=_SDR_CLOCKS)


# TMDSEncoder -------------------------------------------------------------------------------------

class TestTMDSEncoder(unittest.TestCase):
    """Tests for the 10-bit TMDS encoder used by the HDMI PHY.

    The encoder is a 4-stage sync pipeline: computing n1d, computing q_m,
    computing n0/n1 of q_m, and the final encode.  `c`/`de` flow through
    three pipeline flops so there's a 3-cycle latency for control-token
    decisions and a 4-cycle latency for data-encoded output.
    """

    def test_control_tokens(self):
        """With de=0, the output settles to control_tokens[c] after the pipeline fills."""
        dut = TMDSEncoder()

        def gen(dut, c_value):
            yield dut.de.eq(0)
            yield dut.c.eq(c_value)
            yield dut.d.eq(0)
            # Drive the same c/de for enough cycles to drain the pipeline.
            for _ in range(8):
                yield
            out = yield dut.out
            self.assertEqual(out, control_tokens[c_value],
                f"c={c_value}: got out={out:#012b}, expected {control_tokens[c_value]:#012b}")

        for c_val in range(4):
            # Fresh instance per iteration so the pipeline starts empty.
            dut = TMDSEncoder()
            _run(dut, gen(dut, c_val))

    def test_output_width(self):
        """`out` is 10 bits wide — no value from the FSM may exceed 0x3ff."""
        dut = TMDSEncoder()

        def gen(dut):
            yield dut.de.eq(1)
            # Drive every 8-bit value and sample the output after the pipeline.
            for d_val in [0x00, 0x01, 0x55, 0xaa, 0xff]:
                yield dut.d.eq(d_val)
                for _ in range(6):
                    yield
                out = (yield dut.out)
                self.assertLessEqual(out, 0x3ff,
                    f"out={out:#x} exceeds 10-bit range for d={d_val:#x}")

        _run(dut, gen(dut))

    def test_dc_balance_over_random_data(self):
        """TMDS is designed so long sequences of encoded pixels are DC-balanced:
        the running `cnt` stays bounded and the total ones-count converges
        around 5/10 per symbol.  Feed random data and check the aggregate
        ones-count is near 0.5 x (num_symbols x 10)."""
        import random
        dut = TMDSEncoder()
        n_symbols = 1000
        seed = 0xBEEF

        def gen(dut):
            rng = random.Random(seed)
            yield dut.de.eq(1)
            yield dut.c.eq(0)
            # Prime the pipeline.
            for _ in range(5):
                yield
            total_ones = 0
            for _ in range(n_symbols):
                yield dut.d.eq(rng.randrange(256))
                yield
                out = (yield dut.out)
                total_ones += bin(out).count("1")
            # Each symbol has 10 bits.  TMDS DC-balancing aims for roughly a
            # 50% ones density across a long stream; allow 8% slack for the
            # random distribution.
            expected = 0.5 * 10 * n_symbols
            self.assertLess(abs(total_ones - expected), 0.08 * expected,
                f"TMDS DC balance off: got {total_ones} ones, expected ~{expected}")

        _run(dut, gen(dut))


if __name__ == "__main__":
    unittest.main()
