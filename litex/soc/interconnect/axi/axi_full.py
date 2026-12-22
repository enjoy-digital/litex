#
# This file is part of LiteX.
#
# Copyright (c) 2018-2023 Florent Kermarrec <florent@enjoy-digital.fr>
# Copyright (c) 2020 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: BSD-2-Clause

"""AXI4-Full/Lite support for LiteX"""

from math import log2

from functools import reduce
from operator import or_

from migen import *
from migen.genlib import roundrobin

from litex.gen import *
from litex.gen.genlib.misc import WaitTimer

from litex.build.generic_platform import *

from litex.soc.interconnect import stream
from litex.soc.interconnect.axi.axi_common import *
from litex.soc.interconnect.axi.axi_stream import AXIStreamInterface

# AXI Definition -----------------------------------------------------------------------------------

def ax_description(address_width, version="axi4"):
    len_width  = {"axi3":4, "axi4":8}[version]
    lock_width = {"axi3":2, "axi4":1}[version]
    # * present for interconnect with others cores but not used by LiteX.
    return [
        ("addr",   address_width),   # Address Width.
        ("burst",  2),               # Burst type.
        ("len",    len_width),       # Number of data (-1) transfers (up to 16 (AXI3) or 256 (AXI4)).
        ("size",   3),               # Number of bytes (-1) of each data transfer (up to 1024-bit).
        ("lock",   lock_width),      # *
        ("prot",   3),               # *
        ("cache",  4),               # *
        ("qos",    4),               # *
        ("region", 4),               # *
    ]

def w_description(data_width):
    return [
        ("data", data_width),
        ("strb", data_width//8),
    ]

def b_description():
    return [("resp", 2)]

def r_description(data_width):
    return [
        ("resp", 2),
        ("data", data_width),
    ]

class AXIInterface:
    def __init__(self, data_width=32, address_width=32, addressing="byte", id_width=1, version="axi4", clock_domain="sys",
        name          = None,
        bursting      = False,
        aw_user_width = 0,
        w_user_width  = 0,
        b_user_width  = 0,
        ar_user_width = 0,
        r_user_width  = 0,
        mode          = "rw"
    ):
        # Parameters checks.
        # ------------------
        if data_width not in [8, 16, 32, 64, 128, 256, 512, 1024]:
            raise ValueError("Unsupported AXI data-width: {}.".format(data_width))
        if addressing != "byte":
            raise ValueError("AXI only supports byte addressing.")
        if version not in ["axi3", "axi4"]:
            raise ValueError("Unsupported AXI version: {}.".format(version))
        if mode not in ["rw", "r", "w"]:
            raise ValueError("Unsupported AXI mode: {}.".format(mode))

        # Parameters.
        # -----------
        self.data_width    = data_width
        self.address_width = address_width
        self.addressing    = addressing
        self.id_width      = id_width
        self.version       = version
        self.clock_domain  = clock_domain
        self.bursting      = bursting # FIXME: Use or add check.
        self.mode          = mode

        # Write Channels.
        # ---------------
        self.aw = AXIStreamInterface(name=name,
            layout     = ax_description(address_width=address_width, version=version),
            id_width   = id_width,
            user_width = aw_user_width
        )
        self.w = AXIStreamInterface(name=name,
            layout     = w_description(data_width),
            id_width   = {"axi4":0,"axi3":id_width}[version], # No WID on AXI4.
            user_width = w_user_width
        )
        self.b = AXIStreamInterface(name=name,
            layout     = b_description(),
            id_width   = id_width,
            user_width = b_user_width
        )

        # Read Channels.
        # --------------
        self.ar = AXIStreamInterface(name=name,
            layout     = ax_description(address_width=address_width, version=version),
            id_width   = id_width,
            user_width = ar_user_width
        )
        self.r = AXIStreamInterface(name=name,
            layout     = r_description(data_width),
            id_width   = id_width,
            user_width = r_user_width
        )

    def connect_to_pads(self, pads, mode="master"):
        return connect_to_pads(self, pads, mode, axi_full=True)

    def get_ios(self, bus_name="wb"):
        subsignals = []
        for channel in ["aw", "w", "b", "ar", "r"]:
            # Control Signals.
            for name in ["valid", "ready"] + (["last"] if channel in ["w", "r"] else []):
                subsignals.append(Subsignal(channel + name, Pins(1)))

            # Payload/Params Signals.
            channel_layout = (getattr(self, channel).description.payload_layout +
                              getattr(self, channel).description.param_layout)
            for name, width in channel_layout:
                if (name == "dest"):
                    continue # No DEST.
                if (channel == "w") and (name == "id") and (self.version == "axi4"):
                    continue # No WID on AXI4.
                subsignals.append(Subsignal(channel + name, Pins(width)))
        ios = [(bus_name , 0) + tuple(subsignals)]
        return ios

    def connect(self, slave, **kwargs):
        return connect_axi(self, slave, axi_full=True, **kwargs)

    def layout_flat(self):
        return list(axi_layout_flat(self, axi_full=True))

# AXI Remapper -------------------------------------------------------------------------------------

class AXIRemapper(LiteXModule):
    """
    AXI Remapper that supports sequential application of:
    - An initial origin offset and address mask.
    - Region-based remapping from specified source regions to destination regions.
    """
    def __init__(self, master, slave, origin=0, size=None, src_regions=None, dst_regions=None):
        # Parameters.
        # -----------
        src_regions = src_regions or []
        dst_regions = dst_regions or []
        if len(src_regions) != len(dst_regions):
            raise ValueError("AXI remapper source/destination region count mismatch.")

        # Master to Slave.
        # ----------------
        self.comb += master.connect(slave)

        # Origin Remapping.
        # -----------------
        # Compute Address Mask.
        if size is None:
            size = 2**master.address_width
        if size != 2**int(log2(size)):
            raise ValueError(f"Remapper size must be a power of 2 (got 0x{size:x}).")
        mask = 2**int(log2(size)) - 1

        def remap_address(master_addr, slave_addr):
            adr_remap = Signal(len(master_addr) + 1)
            self.comb += [
                adr_remap.eq(origin | (master_addr & mask)),
                slave_addr.eq(adr_remap),
            ]

            # Regions Remapping.
            # ------------------
            for src_region, dst_region in zip(src_regions, dst_regions):
                dst_adr = Signal(len(master_addr) + 1)
                active  = Signal()
                self.comb += [
                    dst_adr.eq(dst_region.origin + adr_remap - src_region.origin),
                    active.eq((adr_remap >= src_region.origin) & (adr_remap < (src_region.origin + src_region.size))),
                    If(active, slave_addr.eq(dst_adr))
                ]

        # Apply Address Origin/Mask/Region Remapping.
        remap_address(master.aw.addr, slave.aw.addr)
        remap_address(master.ar.addr, slave.ar.addr)

# AXI Offset ---------------------------------------------------------------------------------------

class AXIOffset(LiteXModule):
    """Removes offset from AXI addresses."""
    def __init__(self, master, slave, offset=0x00000000):

        # Address Mask and Shift.
        self.comb += master.connect(slave)
        self.comb += slave.aw.addr.eq(master.aw.addr - offset)
        self.comb += slave.ar.addr.eq(master.ar.addr - offset)

# AXI Bursts to Beats ------------------------------------------------------------------------------

class AXIBurst2Beat(LiteXModule):
    def __init__(self, ax_burst, ax_beat, capabilities={BURST_FIXED, BURST_INCR, BURST_WRAP}):
        assert BURST_FIXED in capabilities

        # # #

        beat_count  = Signal(8)
        beat_size   = Signal(8 + 4)
        beat_offset = Signal((8 + 4 + 1, True))
        beat_wrap   = Signal(8 + 4)

        # Compute parameters
        self.comb += beat_size.eq(1 << ax_burst.size)
        self.comb += beat_wrap.eq(ax_burst.len << ax_burst.size)

        # Combinatorial logic
        self.comb += [
            ax_beat.valid.eq(ax_burst.valid | ~ax_beat.first),
            ax_beat.first.eq(beat_count == 0),
            ax_beat.last.eq(beat_count == ax_burst.len),
            ax_beat.addr.eq(ax_burst.addr + beat_offset),
            ax_beat.id.eq(ax_burst.id),
            If(ax_beat.ready,
                If(ax_beat.last,
                    ax_burst.ready.eq(1)
                )
            )
        ]

        # Synchronous logic
        self.sync += [
            If(ax_beat.valid & ax_beat.ready,
                If(ax_beat.last,
                    beat_count.eq(0),
                    beat_offset.eq(0)
                ).Else(
                    beat_count.eq(beat_count + 1),
                    If(((ax_burst.burst == BURST_INCR) & (BURST_INCR in capabilities)) |
                       ((ax_burst.burst == BURST_WRAP) & (BURST_WRAP in capabilities)),
                        beat_offset.eq(beat_offset + beat_size)
                    )
                ),
                If((ax_burst.burst == BURST_WRAP) & (BURST_WRAP in capabilities),
                    If((ax_beat.addr & beat_wrap) == beat_wrap,
                        beat_offset.eq(beat_offset - beat_wrap)
                    )
                )
            )
        ]

# AXI Data-Width Converter -------------------------------------------------------------------------

class AXIUpConverter(LiteXModule):
    """AXI4-Full data-width up-converter.

    Increases the data width of an AXI master from `dw_from` to `dw_to` (with `dw_to > dw_from`,
    power-of-2 multiple).

    By default, each narrow beat is converted into its own wide single-beat transfer. This supports
    every burst type/size, but a wide word is accessed per narrow beat: a narrow INCR burst reads
    `ratio` times more data than needed and writes partial-strobe wide words.

    With `merge_bursts=True`, full-width INCR bursts are instead merged into one wide INCR burst
    covering the wide words they touch: each wide read word returns up to `ratio` narrow beats, and
    the narrow write beats of a wide word are combined into a single wide beat (full strobes except
    at an unaligned start/end of the burst). This reduces the traffic on the wide side and avoids
    read-modify-write cycles on slaves without byte enables (ex: DRAM without DM pins or with ECC).
    Other bursts (FIXED, WRAP, narrow transfers, or a wide length not fitting the slave's AXI
    version) use the per-beat path; switching between the two paths waits for the outstanding
    bursts of the other path to complete. As with the per-beat path, the slave must return its
    responses in request order.
    """
    def __init__(self, axi_from, axi_to, merge_bursts=False):
        dw_from  = len(axi_from.r.data)
        dw_to    = len(axi_to.r.data)
        ratio    = int(dw_to//dw_from)
        assert dw_from*ratio == dw_to

        # Optional burst merging (INCR bursts merged, others through a per-beat converter).
        if merge_bursts:
            self.add_burst_merging(axi_from, axi_to)
            return

        # # #

        lane_bits = log2_int(ratio)
        lane_lsb  = log2_int(dw_from//8)

        # Convert each narrow AXI beat into one wide single-beat transfer. This preserves the
        # address-selected data/strb lane for short or unaligned bursts.

        # Write path -------------------------------------------------------------------------------

        aw = AXIStreamInterface(
            layout   = ax_description(axi_from.address_width, version=axi_from.version),
            id_width = axi_from.id_width)
        self.submodules.aw_burst2beat = AXIBurst2Beat(axi_from.aw, aw)

        aw_layout = [
            ("addr",   len(axi_to.aw.addr)),
            ("size",   len(axi_to.aw.size)),
            ("lock",   len(axi_to.aw.lock)),
            ("prot",   len(axi_to.aw.prot)),
            ("cache",  len(axi_to.aw.cache)),
            ("qos",    len(axi_to.aw.qos)),
            ("region", len(axi_to.aw.region)),
            ("id",     len(axi_to.aw.id)),
            ("dest",   len(axi_to.aw.dest)),
            ("user",   len(axi_to.aw.user)),
            ("lane",   lane_bits),
        ]
        aw_cmd  = stream.SyncFIFO(aw_layout, 16)
        aw_data = stream.SyncFIFO([("lane", lane_bits)], 16)
        b_info  = stream.SyncFIFO([("id", len(axi_to.b.id))], 16)
        self.submodules += aw_cmd, aw_data, b_info

        aw_fifos_ready = Signal()
        self.comb += [
            aw_fifos_ready.eq(aw_cmd.sink.ready & aw_data.sink.ready),
            aw.ready.eq(aw_fifos_ready),

            aw_cmd.sink.valid.eq(aw.valid & aw_data.sink.ready),
            aw_cmd.sink.addr.eq(aw.addr),
            aw_cmd.sink.size.eq(axi_from.aw.size),
            aw_cmd.sink.lock.eq(axi_from.aw.lock),
            aw_cmd.sink.prot.eq(axi_from.aw.prot),
            aw_cmd.sink.cache.eq(axi_from.aw.cache),
            aw_cmd.sink.qos.eq(axi_from.aw.qos),
            aw_cmd.sink.region.eq(axi_from.aw.region),
            aw_cmd.sink.id.eq(aw.id),
            aw_cmd.sink.dest.eq(axi_from.aw.dest),
            aw_cmd.sink.user.eq(axi_from.aw.user),
            aw_cmd.sink.lane.eq(aw.addr[lane_lsb:lane_lsb + lane_bits]),
            aw_cmd.sink.last.eq(aw.last),

            aw_data.sink.valid.eq(aw.valid & aw_cmd.sink.ready),
            aw_data.sink.lane.eq(aw.addr[lane_lsb:lane_lsb + lane_bits]),
        ]

        self.comb += [
            axi_to.aw.valid.eq(aw_cmd.source.valid & b_info.sink.ready),
            axi_to.aw.addr.eq(aw_cmd.source.addr),
            axi_to.aw.burst.eq(BURST_INCR),
            axi_to.aw.len.eq(0),
            axi_to.aw.size.eq(aw_cmd.source.size),
            axi_to.aw.lock.eq(aw_cmd.source.lock),
            axi_to.aw.prot.eq(aw_cmd.source.prot),
            axi_to.aw.cache.eq(aw_cmd.source.cache),
            axi_to.aw.qos.eq(aw_cmd.source.qos),
            axi_to.aw.region.eq(aw_cmd.source.region),
            axi_to.aw.id.eq(aw_cmd.source.id),
            axi_to.aw.dest.eq(aw_cmd.source.dest),
            axi_to.aw.user.eq(aw_cmd.source.user),
            aw_cmd.source.ready.eq(axi_to.aw.ready & b_info.sink.ready),

            b_info.sink.valid.eq(aw_cmd.source.valid & axi_to.aw.ready),
            b_info.sink.id.eq(aw_cmd.source.id),
            b_info.sink.last.eq(aw_cmd.source.last),
        ]

        # W Channel.
        self.comb += [
            axi_to.w.valid.eq(axi_from.w.valid & aw_data.source.valid),
            axi_from.w.ready.eq(axi_to.w.ready & aw_data.source.valid),
            aw_data.source.ready.eq(axi_from.w.valid & axi_to.w.ready),
            axi_to.w.data.eq(0),
            axi_to.w.strb.eq(0),
            axi_to.w.last.eq(1),
            axi_to.w.id.eq(axi_from.w.id),
            axi_to.w.dest.eq(axi_from.w.dest),
            axi_to.w.user.eq(axi_from.w.user),
        ]
        for i in range(ratio):
            self.comb += If(aw_data.source.lane == i,
                axi_to.w.data[i*dw_from:(i + 1)*dw_from].eq(axi_from.w.data),
                axi_to.w.strb[i*(dw_from//8):(i + 1)*(dw_from//8)].eq(axi_from.w.strb),
            )

        # B Channel.
        b_resp = Signal(2, reset=RESP_OKAY)
        self.comb += [
            axi_from.b.valid.eq(axi_to.b.valid & b_info.source.valid & b_info.source.last),
            axi_from.b.resp.eq(Mux(axi_to.b.resp != RESP_OKAY, axi_to.b.resp, b_resp)),
            axi_from.b.id.eq(axi_to.b.id),
            axi_from.b.dest.eq(axi_to.b.dest),
            axi_from.b.user.eq(axi_to.b.user),
            axi_to.b.ready.eq(b_info.source.valid & (~b_info.source.last | axi_from.b.ready)),
            b_info.source.ready.eq(axi_to.b.valid & axi_to.b.ready),
        ]
        self.sync += If(axi_to.b.valid & axi_to.b.ready,
            If(b_info.source.last,
                b_resp.eq(RESP_OKAY)
            ).Elif(axi_to.b.resp != RESP_OKAY,
                b_resp.eq(axi_to.b.resp)
            )
        )

        # Read path --------------------------------------------------------------------------------

        ar = AXIStreamInterface(
            layout   = ax_description(axi_from.address_width, version=axi_from.version),
            id_width = axi_from.id_width)
        self.submodules.ar_burst2beat = AXIBurst2Beat(axi_from.ar, ar)

        ar_layout = [
            ("addr",   len(axi_to.ar.addr)),
            ("size",   len(axi_to.ar.size)),
            ("lock",   len(axi_to.ar.lock)),
            ("prot",   len(axi_to.ar.prot)),
            ("cache",  len(axi_to.ar.cache)),
            ("qos",    len(axi_to.ar.qos)),
            ("region", len(axi_to.ar.region)),
            ("id",     len(axi_to.ar.id)),
            ("dest",   len(axi_to.ar.dest)),
            ("user",   len(axi_to.ar.user)),
            ("lane",   lane_bits),
        ]
        ar_cmd = stream.SyncFIFO(ar_layout, 16)
        r_info = stream.SyncFIFO([("lane", lane_bits)], 16)
        r_fifo = stream.SyncFIFO([
            ("data", dw_from),
            ("resp", len(axi_from.r.resp)),
            ("id",   len(axi_from.r.id)),
            ("dest", len(axi_from.r.dest)),
            ("user", len(axi_from.r.user)),
        ], 16)
        self.submodules += ar_cmd, r_info, r_fifo

        self.comb += [
            ar_cmd.sink.valid.eq(ar.valid),
            ar.ready.eq(ar_cmd.sink.ready),
            ar_cmd.sink.addr.eq(ar.addr),
            ar_cmd.sink.size.eq(axi_from.ar.size),
            ar_cmd.sink.lock.eq(axi_from.ar.lock),
            ar_cmd.sink.prot.eq(axi_from.ar.prot),
            ar_cmd.sink.cache.eq(axi_from.ar.cache),
            ar_cmd.sink.qos.eq(axi_from.ar.qos),
            ar_cmd.sink.region.eq(axi_from.ar.region),
            ar_cmd.sink.id.eq(ar.id),
            ar_cmd.sink.dest.eq(axi_from.ar.dest),
            ar_cmd.sink.user.eq(axi_from.ar.user),
            ar_cmd.sink.lane.eq(ar.addr[lane_lsb:lane_lsb + lane_bits]),
            ar_cmd.sink.last.eq(ar.last),
        ]

        self.comb += [
            axi_to.ar.valid.eq(ar_cmd.source.valid & r_info.sink.ready),
            axi_to.ar.addr.eq(ar_cmd.source.addr),
            axi_to.ar.burst.eq(BURST_INCR),
            axi_to.ar.len.eq(0),
            axi_to.ar.size.eq(ar_cmd.source.size),
            axi_to.ar.lock.eq(ar_cmd.source.lock),
            axi_to.ar.prot.eq(ar_cmd.source.prot),
            axi_to.ar.cache.eq(ar_cmd.source.cache),
            axi_to.ar.qos.eq(ar_cmd.source.qos),
            axi_to.ar.region.eq(ar_cmd.source.region),
            axi_to.ar.id.eq(ar_cmd.source.id),
            axi_to.ar.dest.eq(ar_cmd.source.dest),
            axi_to.ar.user.eq(ar_cmd.source.user),
            ar_cmd.source.ready.eq(axi_to.ar.ready & r_info.sink.ready),

            r_info.sink.valid.eq(ar_cmd.source.valid & axi_to.ar.ready),
            r_info.sink.lane.eq(ar_cmd.source.lane),
            r_info.sink.last.eq(ar_cmd.source.last),
        ]

        # R Channel.
        r_data = Signal(dw_from)
        for i in range(ratio):
            self.comb += If(r_info.source.lane == i,
                r_data.eq(axi_to.r.data[i*dw_from:(i + 1)*dw_from])
            )
        self.comb += [
            r_fifo.sink.valid.eq(axi_to.r.valid & r_info.source.valid),
            r_fifo.sink.data.eq(r_data),
            r_fifo.sink.resp.eq(axi_to.r.resp),
            r_fifo.sink.id.eq(axi_to.r.id),
            r_fifo.sink.dest.eq(axi_to.r.dest),
            r_fifo.sink.user.eq(axi_to.r.user),
            r_fifo.sink.last.eq(r_info.source.last),
            axi_to.r.ready.eq(r_info.source.valid & r_fifo.sink.ready),
            r_info.source.ready.eq(axi_to.r.valid & axi_to.r.ready),

            axi_from.r.valid.eq(r_fifo.source.valid),
            axi_from.r.data.eq(r_fifo.source.data),
            axi_from.r.resp.eq(r_fifo.source.resp),
            axi_from.r.last.eq(r_fifo.source.last),
            axi_from.r.id.eq(r_fifo.source.id),
            axi_from.r.dest.eq(r_fifo.source.dest),
            axi_from.r.user.eq(r_fifo.source.user),
            r_fifo.source.ready.eq(axi_from.r.ready),
        ]

    def add_burst_merging(self, axi_from, axi_to):
        dw_from   = len(axi_from.r.data)
        dw_to     = len(axi_to.r.data)
        ratio     = dw_to//dw_from
        lane_bits = log2_int(ratio)
        beat_size = log2_int(dw_from//8)
        word_size = log2_int(dw_to//8)

        def axi_like(axi, data_width):
            return AXIInterface(
                data_width    = data_width,
                address_width = axi.address_width,
                id_width      = axi.id_width,
                version       = axi.version,
                aw_user_width = len(axi.aw.user),
                w_user_width  = len(axi.w.user),
                b_user_width  = len(axi.b.user),
                ar_user_width = len(axi.ar.user),
                r_user_width  = len(axi.r.user),
            )

        # # #

        # Merge path (full-width INCR bursts) and per-beat path (others).
        merge_from = axi_like(axi_from, dw_from)
        merge_to   = axi_like(axi_to,   dw_to)
        beat_from  = axi_like(axi_from, dw_from)
        beat_to    = axi_like(axi_to,   dw_to)
        self.beat_converter = AXIUpConverter(beat_from, beat_to)

        # Merge path: AW/AR Channels.
        # One wide INCR burst per narrow burst, over the wide words touched by the narrow beats:
        # starting at the wide word of the first beat, with (lane + len) >> lane_bits + 1 beats.
        def add_ax_merging(ax_from, ax_to, info):
            lane   = Signal(lane_bits)
            length = Signal(len(ax_from.len) + 1)
            self.comb += [
                lane.eq(ax_from.addr[beat_size:word_size]),
                length.eq(lane + ax_from.len),
                ax_to.valid.eq(ax_from.valid & info.sink.ready),
                ax_to.addr[word_size:].eq(ax_from.addr[word_size:]),
                ax_to.burst.eq(BURST_INCR),
                ax_to.len.eq(length[lane_bits:]),
                ax_to.size.eq(word_size),
                ax_to.lock.eq(ax_from.lock),
                ax_to.prot.eq(ax_from.prot),
                ax_to.cache.eq(ax_from.cache),
                ax_to.qos.eq(ax_from.qos),
                ax_to.region.eq(ax_from.region),
                ax_to.id.eq(ax_from.id),
                ax_to.dest.eq(ax_from.dest),
                ax_to.user.eq(ax_from.user),
                ax_from.ready.eq(ax_to.ready & info.sink.ready),

                info.sink.valid.eq(ax_from.valid & ax_to.ready),
                info.sink.lane.eq(lane),
            ]
            # Mergeable burst: full-width INCR with a wide length supported by the slave.
            mergeable = Signal()
            self.comb += mergeable.eq((ax_from.burst == BURST_INCR) & (ax_from.size == beat_size))
            if ((2**len(ax_from.len) - 1 + ratio - 1) >> lane_bits) >= 2**len(ax_to.len):
                self.comb += If(length[lane_bits:] >= 2**len(ax_to.len), mergeable.eq(0))
            return mergeable

        aw_info  = stream.SyncFIFO([("lane", lane_bits)], 16)
        r_info   = stream.SyncFIFO([("lane", lane_bits), ("len", len(axi_from.ar.len))], 16)
        self.submodules += aw_info, r_info
        aw_merge = add_ax_merging(merge_from.aw, merge_to.aw, aw_info)
        ar_merge = add_ax_merging(merge_from.ar, merge_to.ar, r_info)
        self.comb += r_info.sink.len.eq(merge_from.ar.len)

        # Merge path: W Channel.
        # Narrow beats are buffered until the last lane of the wide word or the last beat of the
        # burst, then emitted as a single wide beat with the combined strobes.
        w_first    = Signal(reset=1)
        w_lane     = Signal(lane_bits)
        w_cur      = Signal(lane_bits)
        w_emit     = Signal()
        w_buf_data = [Signal(dw_from, reset_less=True) for _ in range(ratio)]
        w_buf_strb = [Signal(dw_from//8)               for _ in range(ratio)]
        self.comb += [
            w_cur.eq(Mux(w_first, aw_info.source.lane, w_lane)),
            w_emit.eq((w_cur == (ratio - 1)) | merge_from.w.last),
            merge_to.w.valid.eq(merge_from.w.valid & aw_info.source.valid & w_emit),
            merge_to.w.last.eq(merge_from.w.last),
            merge_to.w.id.eq(merge_from.w.id),
            merge_to.w.dest.eq(merge_from.w.dest),
            merge_to.w.user.eq(merge_from.w.user),
            merge_from.w.ready.eq(aw_info.source.valid & (~w_emit | merge_to.w.ready)),
            aw_info.source.ready.eq(merge_from.w.valid & merge_from.w.ready & merge_from.w.last),
        ]
        for i in range(ratio):
            self.comb += [
                merge_to.w.data[i*dw_from:(i + 1)*dw_from].eq(
                    Mux(w_cur == i, merge_from.w.data, w_buf_data[i])),
                merge_to.w.strb[i*(dw_from//8):(i + 1)*(dw_from//8)].eq(
                    Mux(w_cur == i, merge_from.w.strb, w_buf_strb[i])),
            ]
            self.sync += If(merge_from.w.valid & merge_from.w.ready,
                If(w_emit,
                    w_buf_strb[i].eq(0)
                ).Elif(w_cur == i,
                    w_buf_data[i].eq(merge_from.w.data),
                    w_buf_strb[i].eq(merge_from.w.strb)
                )
            )
        self.sync += If(merge_from.w.valid & merge_from.w.ready,
            If(merge_from.w.last,
                w_first.eq(1)
            ).Else(
                w_first.eq(0),
                w_lane.eq(w_cur + 1)
            )
        )

        # Merge path: B Channel (One wide burst per narrow burst).
        self.comb += merge_to.b.connect(merge_from.b)

        # Merge path: R Channel.
        # Each wide word returns its lanes from the current one, up to the last lane or the last
        # beat of the burst.
        r_first = Signal(reset=1)
        r_lane  = Signal(lane_bits)
        r_cur   = Signal(lane_bits)
        r_count = Signal(len(axi_from.ar.len))
        r_data  = Signal(dw_from)
        self.comb += r_cur.eq(Mux(r_first, r_info.source.lane, r_lane))
        for i in range(ratio):
            self.comb += If(r_cur == i,
                r_data.eq(merge_to.r.data[i*dw_from:(i + 1)*dw_from])
            )
        self.comb += [
            merge_from.r.valid.eq(merge_to.r.valid & r_info.source.valid),
            merge_from.r.data.eq(r_data),
            merge_from.r.resp.eq(merge_to.r.resp),
            merge_from.r.last.eq(r_count == r_info.source.len),
            merge_from.r.id.eq(merge_to.r.id),
            merge_from.r.dest.eq(merge_to.r.dest),
            merge_from.r.user.eq(merge_to.r.user),
            merge_to.r.ready.eq(merge_from.r.ready & r_info.source.valid &
                ((r_cur == (ratio - 1)) | merge_from.r.last)),
            r_info.source.ready.eq(merge_from.r.valid & merge_from.r.ready & merge_from.r.last),
        ]
        self.sync += If(merge_from.r.valid & merge_from.r.ready,
            If(merge_from.r.last,
                r_first.eq(1),
                r_count.eq(0)
            ).Else(
                r_first.eq(0),
                r_count.eq(r_count + 1),
                r_lane.eq(r_cur + 1)
            )
        )

        # Path selection.
        # A burst is routed to its path once the outstanding bursts of the other path (if any) have
        # completed; the data/response channels then follow the path of the outstanding bursts.
        def add_path_selection(ax_from, ax_merge, ax_beat, mergeable, done):
            path    = Signal() # Path of the outstanding bursts (1: Merge path).
            pending = Signal(8)
            ax_ok   = Signal()
            self.comb += [
                ax_ok.eq((mergeable == path) & (pending != (2**len(pending) - 1))),
                ax_from.connect(ax_merge, omit={"valid", "ready"}),
                ax_from.connect(ax_beat,  omit={"valid", "ready"}),
                ax_merge.valid.eq(ax_from.valid & ax_ok &  mergeable),
                ax_beat.valid.eq( ax_from.valid & ax_ok & ~mergeable),
                ax_from.ready.eq(ax_ok & Mux(mergeable, ax_merge.ready, ax_beat.ready)),
            ]
            self.sync += [
                If((pending == 0) & ax_from.valid,
                    path.eq(mergeable)
                ),
                If(ax_from.valid & ax_from.ready & ~done,
                    pending.eq(pending + 1)
                ).Elif(done & ~(ax_from.valid & ax_from.ready),
                    pending.eq(pending - 1)
                )
            ]
            return path

        w_path = add_path_selection(axi_from.aw, merge_from.aw, beat_from.aw, aw_merge,
            done = axi_from.b.valid & axi_from.b.ready)
        r_path = add_path_selection(axi_from.ar, merge_from.ar, beat_from.ar, ar_merge,
            done = axi_from.r.valid & axi_from.r.ready & axi_from.r.last)
        self.comb += [
            If(w_path,
                axi_from.w.connect(merge_from.w),
                merge_from.b.connect(axi_from.b),
                merge_to.aw.connect(axi_to.aw),
                merge_to.w.connect(axi_to.w),
                axi_to.b.connect(merge_to.b),
            ).Else(
                axi_from.w.connect(beat_from.w),
                beat_from.b.connect(axi_from.b),
                beat_to.aw.connect(axi_to.aw),
                beat_to.w.connect(axi_to.w),
                axi_to.b.connect(beat_to.b),
            ),
            If(r_path,
                merge_from.r.connect(axi_from.r),
                merge_to.ar.connect(axi_to.ar),
                axi_to.r.connect(merge_to.r),
            ).Else(
                beat_from.r.connect(axi_from.r),
                beat_to.ar.connect(axi_to.ar),
                axi_to.r.connect(beat_to.r),
            ),
        ]

class AXIDownConverter(LiteXModule):
    """AXI4-Full data-width down-converter.

    Reduces the data width of an AXI4 master from `dw_from` to `dw_to` (with `dw_from > dw_to`,
    integer multiple). The master sees full AXI4 semantics including bursts of any type
    (FIXED, INCR, WRAP).

    INCR/WRAP/FIXED-1 take the cheap combinational fast path: 1 wide AW becomes 1 narrow AW with
    `len*ratio - 1`, and the W/R streams use a `StrideConverter` to split/merge data ratio:1.

    FIXED bursts of length > 1 (every wide beat targets the same address X) cannot be expressed
    as a single narrow AXI4 burst — neither narrow-INCR (marches forward) nor narrow-FIXED
    (would only write the bottom bytes) preserves the semantics. So they take a slower FSM path
    that issues `len + 1` separate narrow INCR-`ratio` bursts back-to-back, all at the captured
    wide address. The W stream's `last` is overridden to fire every ratio-th narrow beat, the
    R stream's `last` is overridden to fire only on the final wide beat, and the L narrow B
    responses are coalesced into a single wide B (worst-resp wins).
    """
    def __init__(self, axi_from, axi_to):
        dw_from  = len(axi_from.r.data)
        dw_to    = len(axi_to.r.data)
        ratio    = int(dw_from//dw_to)
        assert dw_from == dw_to*ratio

        wide_size_log2   = log2_int(dw_from // 8)
        narrow_size_log2 = log2_int(dw_to   // 8)

        # ==========================================================================================
        # Write path: AW / W / B
        # ==========================================================================================

        # Captures (FIXED-multi-beat path).
        cap_aw_addr   = Signal.like(axi_from.aw.addr)
        cap_aw_len    = Signal.like(axi_from.aw.len)
        cap_aw_size   = Signal.like(axi_from.aw.size)
        cap_aw_id     = Signal.like(axi_from.aw.id)
        cap_aw_lock   = Signal.like(axi_from.aw.lock)
        cap_aw_prot   = Signal.like(axi_from.aw.prot)
        cap_aw_cache  = Signal.like(axi_from.aw.cache)
        cap_aw_qos    = Signal.like(axi_from.aw.qos)
        cap_aw_region = Signal.like(axi_from.aw.region)
        cap_aw_lane   = Signal(max=max(ratio, 2))

        aw_emit_count    = Signal.like(axi_from.aw.len)
        b_collect_count  = Signal.like(axi_from.aw.len)
        b_collected_resp = Signal(2)
        w_subbeat_count  = Signal(max=max(ratio, 2))

        cap_aw_incr   = Signal()    # Captured burst advances address (INCR) in the slow path.

        fixed_aw_active  = Signal() # asserted while AW FSM is in any FIXED-* state.
        narrow_aw_active = Signal() # asserted while a single-beat narrow write is pending.

        # Maximum wide len convertible to a single narrow burst (AXI len is 8-bit: 256 beats max).
        # Longer INCR bursts are routed through the per-wide-beat slow path; note that WRAP bursts
        # (len <= 15 per spec) can only overflow for ratio > 16, which is not supported.
        max_fast_len = (256 >> log2_int(ratio)) - 1

        aw_narrow_pending = Signal()

        is_aw_narrow = (axi_from.aw.len == 0) & (axi_from.aw.size <= narrow_size_log2)
        is_aw_slow = ((axi_from.aw.burst == BURST_FIXED) & (axi_from.aw.len != 0)) | \
                     (axi_from.aw.len > max_fast_len)

        # The narrow path must not take over the W/B channels while an earlier write is pending.
        self.aw_counter = aw_counter = _AXIRequestCounter(
            request  = axi_from.aw.valid & axi_from.aw.ready,
            response = axi_from.b.valid  & axi_from.b.ready,
        )
        aw_drained   = aw_counter.empty
        aw_available = ~aw_counter.full

        aw_fsm = FSM(reset_state="IDLE")
        self.aw_fsm = aw_fsm

        aw_fsm.act("IDLE",
            If(narrow_aw_active,
                axi_from.aw.ready.eq(0),
            ).Elif(is_aw_narrow,
                aw_narrow_pending.eq(axi_from.aw.valid & aw_drained),
                axi_to.aw.valid.eq(axi_from.aw.valid & aw_drained),
                axi_to.aw.addr.eq(axi_from.aw.addr),
                axi_to.aw.len.eq(0),
                axi_to.aw.size.eq(axi_from.aw.size),
                axi_to.aw.burst.eq(BURST_INCR),
                axi_to.aw.id.eq(axi_from.aw.id),
                axi_to.aw.lock.eq(axi_from.aw.lock),
                axi_to.aw.prot.eq(axi_from.aw.prot),
                axi_to.aw.cache.eq(axi_from.aw.cache),
                axi_to.aw.qos.eq(axi_from.aw.qos),
                axi_to.aw.region.eq(axi_from.aw.region),
                axi_to.aw.dest.eq(axi_from.aw.dest),
                axi_to.aw.user.eq(axi_from.aw.user),
                axi_from.aw.ready.eq(axi_to.aw.ready & aw_drained),
                If(axi_from.aw.valid & axi_from.aw.ready,
                    NextValue(cap_aw_lane, axi_from.aw.addr[narrow_size_log2:wide_size_log2]),
                    NextValue(narrow_aw_active, 1),
                ),
            ).Elif(~is_aw_slow,
                # Fast path: combinational forward with len/size/burst conversion. The narrow side
                # always runs full-width beats: each wide beat maps to exactly ratio narrow beats
                # (sub-width transfers are handled through the byte strobes; passing a sub-width
                # size through with a ratio-multiplied len generated mismatched narrow addresses).
                axi_to.aw.valid.eq(axi_from.aw.valid & aw_available),
                axi_to.aw.addr.eq(axi_from.aw.addr),
                axi_to.aw.addr[:wide_size_log2].eq(0),
                axi_to.aw.len.eq(((axi_from.aw.len + 1) << log2_int(ratio)) - 1),
                axi_to.aw.size.eq(narrow_size_log2),
                Case(axi_from.aw.burst, {
                    BURST_FIXED:    axi_to.aw.burst.eq(BURST_INCR),  # FIXED-1 = single beat = INCR.
                    BURST_INCR:     axi_to.aw.burst.eq(BURST_INCR),
                    BURST_WRAP:     axi_to.aw.burst.eq(BURST_WRAP),
                    BURST_RESERVED: axi_to.aw.burst.eq(BURST_RESERVED),
                }),
                axi_to.aw.id.eq(axi_from.aw.id),
                axi_to.aw.lock.eq(axi_from.aw.lock),
                axi_to.aw.prot.eq(axi_from.aw.prot),
                axi_to.aw.cache.eq(axi_from.aw.cache),
                axi_to.aw.qos.eq(axi_from.aw.qos),
                axi_to.aw.region.eq(axi_from.aw.region),
                axi_to.aw.dest.eq(axi_from.aw.dest),
                axi_to.aw.user.eq(axi_from.aw.user),
                axi_from.aw.ready.eq(axi_to.aw.ready & aw_available),
            ).Else(
                # Slow path: capture wide AW and switch to FIXED handling.
                axi_from.aw.ready.eq(aw_available),
                If(axi_from.aw.valid & axi_from.aw.ready,
                    NextValue(cap_aw_addr,   axi_from.aw.addr),
                    NextValue(cap_aw_len,    axi_from.aw.len),
                    NextValue(cap_aw_size,   axi_from.aw.size),
                    NextValue(cap_aw_id,     axi_from.aw.id),
                    NextValue(cap_aw_lock,   axi_from.aw.lock),
                    NextValue(cap_aw_prot,   axi_from.aw.prot),
                    NextValue(cap_aw_cache,  axi_from.aw.cache),
                    NextValue(cap_aw_qos,    axi_from.aw.qos),
                    NextValue(cap_aw_region, axi_from.aw.region),
                    NextValue(cap_aw_incr,      axi_from.aw.burst == BURST_INCR),
                    NextValue(aw_emit_count,    0),
                    NextValue(b_collect_count,  0),
                    NextValue(b_collected_resp, RESP_OKAY),
                    NextState("FIXED-EMIT-AW"),
                )
            )
        )
        aw_fsm.act("FIXED-EMIT-AW",
            fixed_aw_active.eq(1),
            axi_to.aw.valid.eq(1),
            # One narrow sub-burst per wide beat: constant address for FIXED, advancing by the
            # wide width for (long) INCR bursts.
            axi_to.aw.addr.eq(cap_aw_addr + Mux(cap_aw_incr, aw_emit_count << wide_size_log2, 0)),
            axi_to.aw.addr[:wide_size_log2].eq(0),
            axi_to.aw.len.eq(ratio - 1),
            axi_to.aw.burst.eq(BURST_INCR),
            axi_to.aw.size.eq(narrow_size_log2),
            axi_to.aw.id.eq(cap_aw_id),
            axi_to.aw.lock.eq(cap_aw_lock),
            axi_to.aw.prot.eq(cap_aw_prot),
            axi_to.aw.cache.eq(cap_aw_cache),
            axi_to.aw.qos.eq(cap_aw_qos),
            axi_to.aw.region.eq(cap_aw_region),
            # Drive b.ready so the previous burst's response is drained while we (re-)emit AW.
            If(axi_to.aw.ready,
                NextState("FIXED-WAIT-B"),
            )
        )
        aw_fsm.act("FIXED-WAIT-B",
            fixed_aw_active.eq(1),
            axi_to.b.ready.eq(1),
            If(axi_to.b.valid,
                If(axi_to.b.resp > b_collected_resp,
                    NextValue(b_collected_resp, axi_to.b.resp),
                ),
                If(aw_emit_count == cap_aw_len,
                    NextState("FIXED-EMIT-B"),
                ).Else(
                    NextValue(aw_emit_count, aw_emit_count + 1),
                    NextState("FIXED-EMIT-AW"),
                )
            )
        )
        aw_fsm.act("FIXED-EMIT-B",
            fixed_aw_active.eq(1),
            axi_from.b.valid.eq(1),
            axi_from.b.id.eq(cap_aw_id),
            axi_from.b.resp.eq(b_collected_resp),
            If(axi_from.b.ready,
                NextState("IDLE"),
            )
        )

        # W Channel: StrideConverter for data/strb, with `last` overridden in FIXED mode so each
        # ratio-block of narrow beats looks like an independent narrow burst.
        w_converter = stream.StrideConverter(
            description_from = [("data", dw_from), ("strb", dw_from // 8)],
            description_to   = [("data",   dw_to), ("strb",   dw_to // 8)],
        )
        self.submodules += w_converter

        narrow_w_data  = Signal(dw_to)
        narrow_w_strb  = Signal(dw_to//8)
        narrow_w_cases = {}
        for i in range(ratio):
            narrow_w_cases[i] = [
                narrow_w_data.eq(axi_from.w.data[i*dw_to:(i + 1)*dw_to]),
                narrow_w_strb.eq(axi_from.w.strb[i*(dw_to//8):(i + 1)*(dw_to//8)]),
            ]

        self.comb += [
            narrow_w_data.eq(0),
            narrow_w_strb.eq(0),
            Case(cap_aw_lane, narrow_w_cases),

            w_converter.sink.valid.eq(axi_from.w.valid & ~narrow_aw_active & ~aw_narrow_pending),
            w_converter.sink.data.eq(axi_from.w.data),
            w_converter.sink.strb.eq(axi_from.w.strb),
            w_converter.sink.last.eq(axi_from.w.last),

            If(narrow_aw_active,
                axi_to.w.valid.eq(axi_from.w.valid),
                axi_to.w.data.eq(narrow_w_data),
                axi_to.w.strb.eq(narrow_w_strb),
                axi_to.w.last.eq(axi_from.w.last),
                axi_to.w.id.eq(axi_from.w.id),
                axi_to.w.dest.eq(axi_from.w.dest),
                axi_to.w.user.eq(axi_from.w.user),
                axi_from.w.ready.eq(axi_to.w.ready),
                w_converter.source.ready.eq(0),
            ).Else(
                axi_to.w.valid.eq(w_converter.source.valid),
                axi_to.w.data.eq(w_converter.source.data),
                axi_to.w.strb.eq(w_converter.source.strb),
                w_converter.source.ready.eq(axi_to.w.ready),
                axi_from.w.ready.eq(Mux(aw_narrow_pending, 0, w_converter.sink.ready)),
                axi_to.w.id.eq(axi_from.w.id),
                axi_to.w.dest.eq(axi_from.w.dest),
                axi_to.w.user.eq(axi_from.w.user),
                If(fixed_aw_active,
                    axi_to.w.last.eq(w_subbeat_count == ratio - 1),
                ).Else(
                    axi_to.w.last.eq(w_converter.source.last),
                )
            ),
        ]
        self.sync += [
            If(axi_to.w.valid & axi_to.w.ready & ~narrow_aw_active,
                If(w_subbeat_count == ratio - 1,
                    w_subbeat_count.eq(0),
                ).Else(
                    w_subbeat_count.eq(w_subbeat_count + 1),
                )
            )
        ]

        # B Channel: pass-through for non-FIXED. The FSM drives wide-side b.valid/id/resp and
        # narrow-side b.ready in FIXED mode.
        self.comb += If(narrow_aw_active,
            axi_from.b.valid.eq(axi_to.b.valid),
            axi_to.b.ready.eq(axi_from.b.ready),
            axi_from.b.id.eq(axi_to.b.id),
            axi_from.b.resp.eq(axi_to.b.resp),
            axi_from.b.user.eq(axi_to.b.user),
            axi_from.b.dest.eq(axi_to.b.dest),
        ).Elif(~fixed_aw_active,
            axi_from.b.valid.eq(axi_to.b.valid),
            axi_to.b.ready.eq(axi_from.b.ready),
            axi_from.b.id.eq(axi_to.b.id),
            axi_from.b.resp.eq(axi_to.b.resp),
            axi_from.b.user.eq(axi_to.b.user),
            axi_from.b.dest.eq(axi_to.b.dest),
        )
        self.sync += If(narrow_aw_active & axi_to.b.valid & axi_from.b.ready,
            narrow_aw_active.eq(0),
        )

        # ==========================================================================================
        # Read path: AR / R   (mirror of write path)
        # ==========================================================================================

        cap_ar_addr   = Signal.like(axi_from.ar.addr)
        cap_ar_len    = Signal.like(axi_from.ar.len)
        cap_ar_size   = Signal.like(axi_from.ar.size)
        cap_ar_id     = Signal.like(axi_from.ar.id)
        cap_ar_lock   = Signal.like(axi_from.ar.lock)
        cap_ar_prot   = Signal.like(axi_from.ar.prot)
        cap_ar_cache  = Signal.like(axi_from.ar.cache)
        cap_ar_qos    = Signal.like(axi_from.ar.qos)
        cap_ar_region = Signal.like(axi_from.ar.region)
        cap_ar_lane   = Signal(max=max(ratio, 2))

        ar_emit_count = Signal.like(axi_from.ar.len)
        r_wide_count  = Signal.like(axi_from.ar.len)

        cap_ar_incr   = Signal()

        fixed_ar_active  = Signal()
        narrow_ar_active = Signal()
        narrow_r_valid   = Signal()
        narrow_r_data    = Signal(dw_to)
        narrow_r_resp    = Signal.like(axi_from.r.resp)
        narrow_r_id      = Signal.like(axi_from.r.id)
        narrow_r_dest    = Signal.like(axi_from.r.dest)
        narrow_r_user    = Signal.like(axi_from.r.user)

        is_ar_narrow = (axi_from.ar.len == 0) & (axi_from.ar.size <= narrow_size_log2)
        is_ar_slow = ((axi_from.ar.burst == BURST_FIXED) & (axi_from.ar.len != 0)) | \
                     (axi_from.ar.len > max_fast_len)

        # The narrow path must not take over the R channel while an earlier read is pending.
        self.ar_counter = ar_counter = _AXIRequestCounter(
            request  = axi_from.ar.valid & axi_from.ar.ready,
            response = axi_from.r.valid  & axi_from.r.ready & axi_from.r.last,
        )
        ar_drained   = ar_counter.empty
        ar_available = ~ar_counter.full

        ar_fsm = FSM(reset_state="IDLE")
        self.ar_fsm = ar_fsm

        ar_fsm.act("IDLE",
            If(narrow_ar_active,
                axi_from.ar.ready.eq(0),
            ).Elif(is_ar_narrow,
                axi_to.ar.valid.eq(axi_from.ar.valid & ar_drained),
                axi_to.ar.addr.eq(axi_from.ar.addr),
                axi_to.ar.len.eq(0),
                axi_to.ar.size.eq(axi_from.ar.size),
                axi_to.ar.burst.eq(BURST_INCR),
                axi_to.ar.id.eq(axi_from.ar.id),
                axi_to.ar.lock.eq(axi_from.ar.lock),
                axi_to.ar.prot.eq(axi_from.ar.prot),
                axi_to.ar.cache.eq(axi_from.ar.cache),
                axi_to.ar.qos.eq(axi_from.ar.qos),
                axi_to.ar.region.eq(axi_from.ar.region),
                axi_to.ar.dest.eq(axi_from.ar.dest),
                axi_to.ar.user.eq(axi_from.ar.user),
                axi_from.ar.ready.eq(axi_to.ar.ready & ar_drained),
                If(axi_from.ar.valid & axi_from.ar.ready,
                    NextValue(cap_ar_lane, axi_from.ar.addr[narrow_size_log2:wide_size_log2]),
                    NextValue(narrow_ar_active, 1),
                ),
            ).Elif(~is_ar_slow,
                # Fast path (see AW fast path: full-width narrow beats).
                axi_to.ar.valid.eq(axi_from.ar.valid & ar_available),
                axi_to.ar.addr.eq(axi_from.ar.addr),
                axi_to.ar.addr[:wide_size_log2].eq(0),
                axi_to.ar.len.eq(((axi_from.ar.len + 1) << log2_int(ratio)) - 1),
                axi_to.ar.size.eq(narrow_size_log2),
                Case(axi_from.ar.burst, {
                    BURST_FIXED:    axi_to.ar.burst.eq(BURST_INCR),
                    BURST_INCR:     axi_to.ar.burst.eq(BURST_INCR),
                    BURST_WRAP:     axi_to.ar.burst.eq(BURST_WRAP),
                    BURST_RESERVED: axi_to.ar.burst.eq(BURST_RESERVED),
                }),
                axi_to.ar.id.eq(axi_from.ar.id),
                axi_to.ar.lock.eq(axi_from.ar.lock),
                axi_to.ar.prot.eq(axi_from.ar.prot),
                axi_to.ar.cache.eq(axi_from.ar.cache),
                axi_to.ar.qos.eq(axi_from.ar.qos),
                axi_to.ar.region.eq(axi_from.ar.region),
                axi_to.ar.dest.eq(axi_from.ar.dest),
                axi_to.ar.user.eq(axi_from.ar.user),
                axi_from.ar.ready.eq(axi_to.ar.ready & ar_available),
            ).Else(
                axi_from.ar.ready.eq(ar_available),
                If(axi_from.ar.valid & axi_from.ar.ready,
                    NextValue(cap_ar_addr,   axi_from.ar.addr),
                    NextValue(cap_ar_len,    axi_from.ar.len),
                    NextValue(cap_ar_size,   axi_from.ar.size),
                    NextValue(cap_ar_id,     axi_from.ar.id),
                    NextValue(cap_ar_lock,   axi_from.ar.lock),
                    NextValue(cap_ar_prot,   axi_from.ar.prot),
                    NextValue(cap_ar_cache,  axi_from.ar.cache),
                    NextValue(cap_ar_qos,    axi_from.ar.qos),
                    NextValue(cap_ar_region, axi_from.ar.region),
                    NextValue(cap_ar_incr,   axi_from.ar.burst == BURST_INCR),
                    NextValue(ar_emit_count, 0),
                    NextValue(r_wide_count,  0),
                    NextState("FIXED-EMIT-AR"),
                )
            )
        )
        ar_fsm.act("FIXED-EMIT-AR",
            fixed_ar_active.eq(1),
            axi_to.ar.valid.eq(1),
            axi_to.ar.addr.eq(cap_ar_addr + Mux(cap_ar_incr, ar_emit_count << wide_size_log2, 0)),
            axi_to.ar.addr[:wide_size_log2].eq(0),
            axi_to.ar.len.eq(ratio - 1),
            axi_to.ar.burst.eq(BURST_INCR),
            axi_to.ar.size.eq(narrow_size_log2),
            axi_to.ar.id.eq(cap_ar_id),
            axi_to.ar.lock.eq(cap_ar_lock),
            axi_to.ar.prot.eq(cap_ar_prot),
            axi_to.ar.cache.eq(cap_ar_cache),
            axi_to.ar.qos.eq(cap_ar_qos),
            axi_to.ar.region.eq(cap_ar_region),
            If(axi_to.ar.ready,
                NextState("FIXED-DRAIN-R"),
            )
        )
        ar_fsm.act("FIXED-DRAIN-R",
            # Wait for the wide master to consume the wide R beat that this narrow burst feeds
            # via the StrideConverter. Then issue next AR (or finish).
            fixed_ar_active.eq(1),
            If(axi_from.r.valid & axi_from.r.ready,
                If(ar_emit_count == cap_ar_len,
                    NextState("IDLE"),
                ).Else(
                    NextValue(ar_emit_count, ar_emit_count + 1),
                    NextState("FIXED-EMIT-AR"),
                )
            )
        )

        # R Channel: StrideConverter merges narrow:ratio -> 1 wide. last is overridden in FIXED
        # mode (we want exactly one wide last on the final wide beat).
        r_converter = stream.StrideConverter(
            description_from = [("data",   dw_to)],
            description_to   = [("data", dw_from)],
        )
        self.submodules += r_converter

        full_r_resp = Signal.like(axi_from.r.resp)
        full_r_id   = Signal.like(axi_from.r.id)
        full_r_dest = Signal.like(axi_from.r.dest)
        full_r_user = Signal.like(axi_from.r.user)

        narrow_r_wide_data  = Signal(dw_from)
        narrow_r_data_cases = {}
        for i in range(ratio):
            narrow_r_data_cases[i] = narrow_r_wide_data[i*dw_to:(i + 1)*dw_to].eq(narrow_r_data)

        self.comb += [
            r_converter.sink.valid.eq(axi_to.r.valid & ~narrow_ar_active),
            r_converter.sink.data.eq(axi_to.r.data),
            r_converter.sink.last.eq(axi_to.r.last),

            narrow_r_wide_data.eq(0),
            Case(cap_ar_lane, narrow_r_data_cases),

            If(narrow_ar_active,
                axi_to.r.ready.eq(~narrow_r_valid),
                r_converter.source.ready.eq(0),
            ).Else(
                axi_to.r.ready.eq(r_converter.sink.ready),
                r_converter.source.ready.eq(axi_from.r.ready),
            ),

            If(narrow_r_valid,
                axi_from.r.valid.eq(1),
                axi_from.r.data.eq(narrow_r_wide_data),
                axi_from.r.resp.eq(narrow_r_resp),
                axi_from.r.last.eq(1),
                axi_from.r.id.eq(narrow_r_id),
                axi_from.r.dest.eq(narrow_r_dest),
                axi_from.r.user.eq(narrow_r_user),
            ).Else(
                axi_from.r.valid.eq(r_converter.source.valid),
                axi_from.r.data.eq(r_converter.source.data),
                axi_from.r.resp.eq(full_r_resp),
                axi_from.r.id.eq(full_r_id),
                axi_from.r.dest.eq(full_r_dest),
                axi_from.r.user.eq(full_r_user),
                If(fixed_ar_active,
                    axi_from.r.last.eq(r_wide_count == cap_ar_len),
                ).Else(
                    axi_from.r.last.eq(r_converter.source.last),
                )
            ),
        ]
        self.sync += [
            If(axi_from.r.valid & axi_from.r.ready,
                If(fixed_ar_active,
                    If(r_wide_count == cap_ar_len,
                        r_wide_count.eq(0),
                    ).Else(
                        r_wide_count.eq(r_wide_count + 1),
                    )
                )
            )
        ]

        # ID/Resp/User from narrow side: capture id/user/dest on the first narrow sub-beat of
        # each wide beat and accumulate the worst-of resp across the ratio sub-beats. Registering
        # the pass-through unconditionally violated AXI stability (id/resp changed while the wide
        # r.valid was held and the master stalled) and lost errors on non-final sub-beats. The
        # values are stable while the wide beat is pending since the StrideConverter only accepts
        # new narrow beats once the wide beat is consumed.
        r_sub_count = Signal(max=max(ratio, 2))
        self.sync += [
            If(narrow_ar_active & axi_to.r.valid & axi_to.r.ready,
                narrow_r_valid.eq(1),
                narrow_r_data.eq(axi_to.r.data),
                narrow_r_resp.eq(axi_to.r.resp),
                narrow_r_id.eq(axi_to.r.id),
                narrow_r_user.eq(axi_to.r.user),
                narrow_r_dest.eq(axi_to.r.dest),
            ),
            If(narrow_r_valid & axi_from.r.ready,
                narrow_r_valid.eq(0),
                narrow_ar_active.eq(0),
            ),
            If(axi_to.r.valid & axi_to.r.ready & ~narrow_ar_active,
                If(r_sub_count == 0,
                    full_r_id.eq(  axi_to.r.id),
                    full_r_user.eq(axi_to.r.user),
                    full_r_dest.eq(axi_to.r.dest),
                    full_r_resp.eq(axi_to.r.resp),
                ).Elif(axi_to.r.resp > full_r_resp,
                    full_r_resp.eq(axi_to.r.resp),
                ),
                If(r_sub_count == (ratio - 1),
                    r_sub_count.eq(0),
                ).Else(
                    r_sub_count.eq(r_sub_count + 1),
                )
            )
        ]

class AXIConverter(LiteXModule):
    """AXI data width converter"""
    def __init__(self, master, slave, merge_bursts=False):
        self.master = master
        self.slave  = slave

        # # #

        dw_from = len(master.r.data)
        dw_to   = len(slave.r.data)
        ratio   = dw_from/dw_to

        if ratio > 1:
            self.submodules += AXIDownConverter(master, slave)
        elif ratio < 1:
            self.submodules += AXIUpConverter(master, slave, merge_bursts=merge_bursts)
        else:
            self.comb += master.connect(slave)

# AXI Clock Domain Crossing ------------------------------------------------------------------------

class AXIClockDomainCrossing(LiteXModule):
    """AXI Clock Domain Crossing

    One stream.ClockDomainCrossing (AsyncFIFO) per AXI channel; depth (FIFO depth per channel,
    None: AsyncFIFO default) and buffered (registered FIFO outputs) are passed to each of them.
    """
    def __init__(self, master, slave, cd_from="sys", cd_to="sys", depth=None, buffered=False):
        # Same Clock Domain, direct connection.
        if cd_from == cd_to:
            self.comb += [
                # Write.
                master.aw.connect(slave.aw),
                master.w.connect(slave.w),
                slave.b.connect(master.b),
                # Read.
                master.ar.connect(slave.ar),
                slave.r.connect(master.r),
            ]
        # Clock Domain Crossing.
        else:
            cdc_params = dict(depth=depth, buffered=buffered)
            # Write.
            aw_cdc = stream.ClockDomainCrossing(master.aw.description, cd_from,   cd_to, **cdc_params)
            w_cdc  = stream.ClockDomainCrossing(master.w.description,  cd_from,   cd_to, **cdc_params)
            b_cdc  = stream.ClockDomainCrossing(master.b.description,    cd_to, cd_from, **cdc_params)
            self.submodules += aw_cdc, w_cdc, b_cdc
            self.comb += [
                master.aw.connect(aw_cdc.sink),
                aw_cdc.source.connect(slave.aw),
                master.w.connect(w_cdc.sink),
                w_cdc.source.connect(slave.w),
                slave.b.connect(b_cdc.sink),
                b_cdc.source.connect(master.b),
            ]
            # Read.
            ar_cdc = stream.ClockDomainCrossing(master.ar.description, cd_from,   cd_to, **cdc_params)
            r_cdc  = stream.ClockDomainCrossing(master.r.description,    cd_to, cd_from, **cdc_params)
            self.submodules += ar_cdc, r_cdc
            self.comb += [
                master.ar.connect(ar_cdc.sink),
                ar_cdc.source.connect(slave.ar),
                slave.r.connect(r_cdc.sink),
                r_cdc.source.connect(master.r),
            ]

# AXI Timeout --------------------------------------------------------------------------------------

class AXITimeout(LiteXModule):
    """Protect master against slave timeouts (master _has_ to respond correctly)"""
    def __init__(self, master, cycles):
        self.error = Signal()
        wr_error   = Signal()
        rd_error   = Signal()

        # # #

        self.comb += self.error.eq(wr_error | rd_error)

        wr_timer = WaitTimer(cycles)
        rd_timer = WaitTimer(cycles)
        self.submodules += wr_timer, rd_timer

        def channel_fsm(timer, wait_cond, error, response):
            fsm = FSM(reset_state="WAIT")
            fsm.act("WAIT",
                timer.wait.eq(wait_cond),
                # done is updated in `sync`, so we must make sure that `ready` has not been issued
                # by slave during that single cycle, by checking `timer.wait`.
                If(timer.done & timer.wait,
                    error.eq(1),
                    NextState("RESPOND")
                )
            )
            fsm.act("RESPOND", *response)
            return fsm

        self.wr_fsm = channel_fsm(
            timer     = wr_timer,
            wait_cond = (master.aw.valid & ~master.aw.ready) | (master.w.valid & ~master.w.ready),
            error     = wr_error,
            response  = [
                master.aw.ready.eq(master.aw.valid),
                master.w.ready.eq(master.w.valid),
                master.b.valid.eq(~master.aw.valid & ~master.w.valid),
                master.b.resp.eq(RESP_SLVERR),
                If(master.b.valid & master.b.ready,
                    NextState("WAIT")
                )
            ])

        self.rd_fsm = channel_fsm(
            timer     = rd_timer,
            wait_cond = master.ar.valid & ~master.ar.ready,
            error     = rd_error,
            response  = [
                master.ar.ready.eq(master.ar.valid),
                master.r.valid.eq(~master.ar.valid),
                master.r.last.eq(1),
                master.r.resp.eq(RESP_SLVERR),
                master.r.data.eq(2**len(master.r.data) - 1),
                If(master.r.valid & master.r.ready,
                    NextState("WAIT")
                )
            ])

# AXI Interconnect Components ----------------------------------------------------------------------

class _AXIRequestCounter(LiteXModule):
    def __init__(self, request, response, max_requests=256):
        self.counter = counter = Signal(max=max_requests)
        self.full = full = Signal()
        self.empty = empty = Signal()
        self.stall = stall = Signal()
        self.ready = self.empty

        self.comb += [
            full.eq(counter == max_requests - 1),
            empty.eq(counter == 0),
            stall.eq(request & full),
        ]

        self.sync += [
            If(request & response,
                counter.eq(counter)
            ).Elif(request & ~full,
                counter.eq(counter + 1)
            ).Elif(response & ~empty,
                counter.eq(counter - 1)
            ),
        ]

def _axi_index_bits(n):
    return max(1, (n - 1).bit_length())

def _axi_rr_next(current, requests, n):
    """Round robin: the first requesting index after `current`, else `current` (combinational)."""
    choice = Signal(max=max(2, n))
    cases  = {}
    for c in range(n):
        stmt = choice.eq(current)
        for i in reversed([(c + 1 + k) % n for k in range(n)]):
            stmt = If(requests[i], choice.eq(i)).Else(stmt)
        cases[c] = stmt
    return choice, Case(current, cases)

def _axi_ax_fields(ep):
    """The fields of an address channel carried as they are (all but the ID)."""
    fields = [name for name, _ in ep.description.payload_layout]
    fields += [name for name, _ in ep.description.param_layout if name == "user"]
    return fields

def axi_interleaved_id_width(masters):
    """The target ID width AXIArbiter(..., interleave=True) needs: the masters' IDs and an index."""
    write_masters = [m for m in masters if "w" in m.mode]
    read_masters  = [m for m in masters if "r" in m.mode]
    index_bits    = max([_axi_index_bits(len(ms)) for ms in (write_masters, read_masters) if len(ms)])
    return max(m.id_width for m in masters) + index_bits

class AXIArbiter(LiteXModule):
    """AXI arbiter

    Arbitrate between master interfaces and connect one to the target. New master will not be
    selected until all requests have been responded to. Arbitration for write and read channels is
    done separately.

    interleave: for masters that keep several bursts in flight (DMAs, streaming readers) on one
    target port (a memory controller): the default mode then leaves the port idle at every switch
    between masters. With interleave=True:

    - reads: AR is arbitrated per request (round robin), the master's index rides in the upper
      target ID bits and the R beats are routed back by them: every master keeps its own bursts in
      flight and the target serves them in the order its IDs allow (in order per ID). With
      `r_buffer`, each master's beats land in a FIFO of their own first, so a master that drains
      slowly does not stall the target for the others: size it to the beats a master can have in
      flight.
    - writes: each master's AW is taken into a small queue and its W beats into a buffer of
      `w_buffer` beats (at least its longest burst); an AW goes to the target only once its whole
      burst is buffered, then the W beats follow in AW order (AXI4 has no WID). A master whose
      write data waits on another master's progress can not block the port. A target that waits
      for WVALID before it takes the AW is served too. B is routed back by the upper ID bits.

    The target's ID width must hold the masters' IDs and the index: axi_interleaved_id_width().
    AXI4 only.
    """
    def __init__(self, masters, target, interleave=False, w_queue_depth=8, w_buffer=32, r_buffer=0):
        if interleave:
            self.add_interleaved(masters, target, w_queue_depth, w_buffer, r_buffer)
            return
        write_masters = [m for m in masters if "w" in m.mode]
        read_masters  = [m for m in masters if "r" in m.mode]
        self.rr_write = roundrobin.RoundRobin(len(write_masters), roundrobin.SP_CE)
        self.rr_read  = roundrobin.RoundRobin(len(read_masters), roundrobin.SP_CE)

        def get_sig(interface, channel, name):
            return getattr(getattr(interface, channel), name)

        # Mux master->slave signals
        for channel, name, direction in target.layout_flat():
            write = channel in ["aw", "w", "b"]
            rr = self.rr_write if write else self.rr_read
            m_masters = write_masters if write else read_masters
            if len(m_masters) == 0:
                continue
            if direction == DIR_M_TO_S:
                choices = Array(get_sig(m, channel, name) for m in m_masters)
                self.comb += get_sig(target, channel, name).eq(choices[rr.grant])

        # Connect slave->master signals
        for channel, name, direction in target.layout_flat():
            write = channel in ["aw", "w", "b"]
            rr = self.rr_write if write else self.rr_read
            m_masters = write_masters if write else read_masters
            if direction == DIR_S_TO_M:
                source = get_sig(target, channel, name)
                for i, m in enumerate(m_masters):
                    dest = get_sig(m, channel, name)
                    if name in ["valid", "ready"]:
                        self.comb += If(rr.grant == i, dest.eq(source))
                    else:
                        self.comb += dest.eq(source)

        # Allow to change rr.grant only after all requests from a master have been responded to.
        if len(write_masters):
            self.wr_lock = wr_lock = _AXIRequestCounter(
                request  = target.aw.valid & target.aw.ready,
                response = target.b.valid  & target.b.ready
            )
        if len(read_masters):
            self.rd_lock = rd_lock = _AXIRequestCounter(
                request  = target.ar.valid & target.ar.ready,
                response = target.r.valid  & target.r.ready & target.r.last
            )

        # Switch to next request only if there are no responses pending.
        if len(write_masters):
            self.comb += self.rr_write.ce.eq(~(target.aw.valid | target.w.valid | target.b.valid) & wr_lock.ready),
        if len(read_masters):
            self.comb += self.rr_read.ce.eq(~(target.ar.valid | target.r.valid) & rd_lock.ready)
        

        # Connect bus requests to round-robin selectors.
        if len(write_masters):
            self.comb += self.rr_write.request.eq(Cat(*[m.aw.valid | m.w.valid | m.b.valid for m in write_masters]))
        if len(read_masters):
            self.comb += self.rr_read.request.eq(Cat(*[m.ar.valid | m.r.valid for m in read_masters]))

    # Interleaving mode ----------------------------------------------------------------------------

    def add_interleaved(self, masters, target, w_queue_depth, w_buffer, r_buffer):
        write_masters = [m for m in masters if "w" in m.mode]
        read_masters  = [m for m in masters if "r" in m.mode]
        id_width      = max(m.id_width for m in masters)
        for m in masters + [target]:
            if m.version != "axi4":
                raise ValueError("AXIArbiter interleave mode is AXI4 only.")
        for m in masters:
            if m.data_width != target.data_width:
                raise ValueError("AXIArbiter interleave mode needs the masters' data width on the target.")
            if m.address_width > target.address_width:
                raise ValueError("AXIArbiter interleave mode needs the masters' address width on the target.")
        if target.id_width < axi_interleaved_id_width(masters):
            raise ValueError("AXIArbiter interleave mode: the target ID width ({}) must hold the "
                "masters' IDs and their index ({}).".format(target.id_width, axi_interleaved_id_width(masters)))

        # # #

        if len(read_masters):
            self.add_interleaved_reads(read_masters, target, id_width, r_buffer)
        if len(write_masters):
            self.add_interleaved_writes(write_masters, target, id_width, w_queue_depth, w_buffer)

    @staticmethod
    def _tag(m_id, id_width, index, index_bits):
        """A master's ID padded to `id_width` bits, its index above."""
        pad = id_width - len(m_id)
        return Cat(m_id, C(0, pad), C(index, index_bits)) if pad else Cat(m_id, C(index, index_bits))

    def add_interleaved_reads(self, masters, target, id_width, r_buffer):
        n          = len(masters)
        index_bits = _axi_index_bits(n)
        fields     = _axi_ax_fields(target.ar)

        # Read Address: per-request round robin.
        ar_sel  = Signal(max=max(2, n))
        ar_cur  = Signal(max=max(2, n)) # The master presented this cycle.
        ar_hold = Signal()              # A request was presented and not taken: keep it.
        ar_pick, ar_case = _axi_rr_next(ar_sel, [m.ar.valid for m in masters], n)
        self.comb += ar_case
        self.comb += If(ar_hold, ar_cur.eq(ar_sel)).Else(ar_cur.eq(ar_pick))
        for i, m in enumerate(masters):
            self.comb += If(ar_cur == i,
                target.ar.valid.eq(m.ar.valid),
                *[getattr(target.ar, f).eq(getattr(m.ar, f)) for f in fields],
                target.ar.id.eq(self._tag(m.ar.id, id_width, i, index_bits)),
                m.ar.ready.eq(target.ar.ready),
            )
        self.sync += [
            ar_sel.eq(ar_cur),
            ar_hold.eq(target.ar.valid & ~target.ar.ready),
        ]

        # Read Data: back by the index bits.
        r_index  = Signal(index_bits)
        r_readys = []
        self.comb += r_index.eq(target.r.id[id_width:id_width + index_bits])
        for i, m in enumerate(masters):
            if r_buffer:
                fifo = stream.SyncFIFO([("data", target.data_width), ("resp", 2), ("id", m.id_width)],
                    depth    = r_buffer,
                    buffered = True,
                )
                self.add_module(name=f"r_buffer{i}", module=fifo)
                self.comb += [
                    fifo.sink.valid.eq(target.r.valid & (r_index == i)),
                    fifo.sink.last.eq(target.r.last),
                    fifo.sink.data.eq(target.r.data),
                    fifo.sink.resp.eq(target.r.resp),
                    fifo.sink.id.eq(target.r.id[:m.id_width]),
                    m.r.valid.eq(fifo.source.valid),
                    m.r.last.eq(fifo.source.last),
                    m.r.data.eq(fifo.source.data),
                    m.r.resp.eq(fifo.source.resp),
                    m.r.id.eq(fifo.source.id),
                    fifo.source.ready.eq(m.r.ready),
                ]
                r_readys.append(fifo.sink.ready)
            else:
                self.comb += [
                    m.r.valid.eq(target.r.valid & (r_index == i)),
                    m.r.last.eq(target.r.last),
                    m.r.data.eq(target.r.data),
                    m.r.resp.eq(target.r.resp),
                    m.r.id.eq(target.r.id[:m.id_width]),
                ]
                r_readys.append(m.r.ready)
        self.comb += target.r.ready.eq(Array(r_readys)[r_index])

    def add_interleaved_writes(self, masters, target, id_width, w_queue_depth, w_buffer):
        n          = len(masters)
        index_bits = _axi_index_bits(n)
        fields     = _axi_ax_fields(target.aw)
        dw         = target.data_width

        # Write Data: buffered per master; `bursts[i]` counts its complete bursts not yet granted.
        w_buffers = []
        bursts    = []
        for i, m in enumerate(masters):
            fifo = stream.SyncFIFO([("data", dw), ("strb", dw//8)], depth=w_buffer, buffered=True)
            self.add_module(name=f"w_buffer{i}", module=fifo)
            self.comb += [
                fifo.sink.valid.eq(m.w.valid),
                fifo.sink.last.eq(m.w.last),
                fifo.sink.data.eq(m.w.data),
                fifo.sink.strb.eq(m.w.strb),
                m.w.ready.eq(fifo.sink.ready),
            ]
            w_buffers.append(fifo)
            bursts.append(Signal(max=w_buffer + 1, name=f"w_bursts{i}"))

        # Write Address: queued per master; per-burst round robin among the masters with a whole
        # burst buffered, the grants queued in AW order for W.
        self.w_order = w_order = stream.SyncFIFO([("index", index_bits)], depth=w_queue_depth)
        aw_queues = []
        for i, m in enumerate(masters):
            layout = [(f, len(getattr(m.aw, f))) for f in fields] + [("id", m.id_width)]
            queue  = stream.SyncFIFO(layout, depth=4)
            self.add_module(name=f"aw_queue{i}", module=queue)
            self.comb += [
                queue.sink.valid.eq(m.aw.valid),
                *[getattr(queue.sink, f).eq(getattr(m.aw, f)) for f in fields],
                queue.sink.id.eq(m.aw.id),
                m.aw.ready.eq(queue.sink.ready),
            ]
            aw_queues.append(queue)
        w_done_early = Signal()
        aw_valid     = Signal()
        aw_sel       = Signal(max=max(2, n))
        aw_cur       = Signal(max=max(2, n))
        aw_hold      = Signal()
        aw_pick, aw_case = _axi_rr_next(aw_sel, [aw_queues[i].source.valid & (bursts[i] != 0) for i in range(n)], n)
        self.comb += aw_case
        self.comb += If(aw_hold, aw_cur.eq(aw_sel)).Else(aw_cur.eq(aw_pick))
        for i, m in enumerate(masters):
            queue = aw_queues[i].source
            self.comb += If(aw_cur == i,
                aw_valid.eq(queue.valid & (bursts[i] != 0)),
                *[getattr(target.aw, f).eq(getattr(queue, f)) for f in fields],
                target.aw.id.eq(self._tag(queue.id, id_width, i, index_bits)),
                queue.ready.eq(target.aw.ready & w_order.sink.ready & (bursts[i] != 0)),
            )
        self.comb += [
            target.aw.valid.eq(aw_valid & w_order.sink.ready),
            w_order.sink.valid.eq(target.aw.valid & target.aw.ready & ~w_done_early),
            w_order.sink.index.eq(aw_cur),
        ]
        self.sync += [
            aw_sel.eq(aw_cur),
            aw_hold.eq(target.aw.valid & ~target.aw.ready),
        ]

        # Burst counts: +1 when a master's WLAST enters its buffer, -1 when its AW is granted.
        aw_fire = Signal()
        self.comb += aw_fire.eq(target.aw.valid & target.aw.ready)
        for i, m in enumerate(masters):
            sink = w_buffers[i].sink
            self.sync += bursts[i].eq(bursts[i] + (sink.valid & sink.ready & sink.last) - (aw_fire & (aw_cur == i)))

        # Write Data out: from the buffer of the master at the head of the AW order until WLAST, or,
        # with the order empty, from the buffer of the master whose AW is presented (a target may
        # wait for WVALID before it takes the AW: its burst is whole in the buffer, so it can go
        # ahead; once its last beat is out before the AW is taken (`ahead`), nothing more is sent
        # until it is, and that AW is not queued).
        ahead        = Signal()
        from_pending = Signal()
        w_index      = Signal(index_bits)
        w_last_fire  = Signal()
        self.comb += [
            from_pending.eq(~w_order.source.valid & target.aw.valid & ~ahead),
            w_index.eq(Mux(w_order.source.valid, w_order.source.index, aw_cur)),
        ]
        for i, m in enumerate(masters):
            source = w_buffers[i].source
            self.comb += If((w_order.source.valid | from_pending) & (w_index == i),
                target.w.valid.eq(source.valid),
                target.w.last.eq(source.last),
                target.w.data.eq(source.data),
                target.w.strb.eq(source.strb),
                source.ready.eq(target.w.ready),
            )
        self.comb += [
            w_last_fire.eq(target.w.valid & target.w.ready & target.w.last),
            w_order.source.ready.eq(w_order.source.valid & w_last_fire),
            # The presented AW's burst completed: in this cycle or before.
            w_done_early.eq(ahead | (from_pending & w_last_fire)),
        ]
        self.sync += [
            If(aw_fire,
                ahead.eq(0),
            ).Elif(from_pending & w_last_fire,
                ahead.eq(1),
            )
        ]

        # Write Response: back by the index bits.
        b_index = Signal(index_bits)
        self.comb += b_index.eq(target.b.id[id_width:id_width + index_bits])
        for i, m in enumerate(masters):
            self.comb += [
                m.b.valid.eq(target.b.valid & (b_index == i)),
                m.b.resp.eq(target.b.resp),
                m.b.id.eq(target.b.id[:m.id_width]),
            ]
        self.comb += target.b.ready.eq(Array([m.b.ready for m in masters])[b_index])

class AXIDecoder(LiteXModule):
    """AXI decoder

    Decode master access to particular slave based on its decoder function.

    slaves: [(decoder, slave), ...]
        List of slaves with address decoders, where `decoder` is a function:
            decoder(Signal(address_width - log2(data_width//8))) -> Signal(1)
        that returns 1 when the slave is selected and 0 otherwise.
    """
    def __init__(self, master, slaves, register=False):
        # TODO: unused register argument
        addr_shift = log2_int(master.data_width//8)

        channels = {
            "write": {"aw", "w", "b"},
            "read":  {"ar", "r"},
        }
        # Reverse mapping: directions[channel] -> "write"/"read".
        directions = {ch: d for d, chs in channels.items() for ch in chs}

        def new_slave_sel():
            return {"write": Signal(len(slaves)), "read":  Signal(len(slaves))}

        slave_sel_dec = new_slave_sel()
        slave_sel_reg = new_slave_sel()
        slave_sel     = new_slave_sel()

        # We need to hold the slave selected until all responses come back.
        # TODO: we could reuse arbiter counters
        locks = {
            "write": _AXIRequestCounter(
                request  = master.aw.valid & master.aw.ready,
                response = master.b.valid  & master.b.ready
            ),
            "read": _AXIRequestCounter(
                request  = master.ar.valid & master.ar.ready,
                response = master.r.valid  & master.r.ready & master.r.last,
            ),
        }
        self.submodules += locks.values()

        def get_sig(interface, channel, name):
            return getattr(getattr(interface, channel), name)

        # # #

        # Decode slave addresses.
        for i, (decoder, bus) in enumerate(slaves):
            if "w" in bus.mode:
                self.comb += slave_sel_dec["write"][i].eq(decoder(master.aw.addr[addr_shift:]))
            if "r" in bus.mode:
                self.comb += slave_sel_dec["read"][i].eq(decoder(master.ar.addr[addr_shift:]))

        # Change the current selection only when we've got all responses.
        for channel in locks.keys():
            self.sync += If(locks[channel].ready, slave_sel_reg[channel].eq(slave_sel_dec[channel]))
        # We have to cut the delaying select.
        for ch, final in slave_sel.items():
            self.comb += [
                If(locks[ch].ready,
                    final.eq(slave_sel_dec[ch])
                ).Else(
                    final.eq(slave_sel_reg[ch])
                )
            ]

        # Block new commands while responses are pending unless they target the already-selected
        # slave: a new command presented through the held (old) selection would otherwise be
        # offered to the wrong slave (mis-route with slaves that pipeline commands).
        cmd_allowed = {}
        for ch in locks.keys():
            cmd_allowed[ch] = Signal()
            self.comb += cmd_allowed[ch].eq(locks[ch].ready | (slave_sel_dec[ch] == slave_sel_reg[ch]))

        # Connect master->slaves signals except valid/ready.
        for i, (_, slave) in enumerate(slaves):
            for channel, name, direction in master.layout_flat():
                # directions[channel][0] will be "w" or "r".
                if directions[channel][0] not in slave.mode:
                    continue
                if direction == DIR_M_TO_S:
                    src = get_sig(master, channel, name)
                    dst = get_sig(slave, channel, name)
                    # Mask master control signals depending on slave selection.
                    if name in ["valid", "ready"]:
                        src = src & slave_sel[directions[channel]][i]
                        # Hold off new commands while blocked on pending responses.
                        if channel in ["aw", "ar"]:
                            src = src & cmd_allowed[directions[channel]]
                    self.comb += dst.eq(src)

        # Connect slave->master signals masking not selected slaves.
        for channel, name, direction in master.layout_flat():
            if direction == DIR_S_TO_M:
                dst = get_sig(master, channel, name)
                masked = []
                for i, (_, slave) in enumerate(slaves):
                    if directions[channel][0] not in slave.mode:
                        continue
                    src = get_sig(slave, channel, name)
                    # Mask depending on channel.
                    mask = Replicate(slave_sel[directions[channel]][i], len(dst))
                    # Hold off new commands while blocked on pending responses (the master must
                    # not see aw/ar ready while its command is not presented to any slave).
                    if channel in ["aw", "ar"]:
                        mask = mask & Replicate(cmd_allowed[directions[channel]], len(dst))
                    masked.append(src & mask)
                if len(masked) > 0:
                    self.comb += dst.eq(reduce(or_, masked))

# AXI Interconnect ---------------------------------------------------------------------------------

def get_check_parameters(ports):
    # FIXME: Add adr_width check.

    # Data-Width.
    data_width = ports[0].data_width
    if len(ports) > 1:
        for port in ports[1:]:
            if port.data_width != data_width:
                raise ValueError(f"AXI Interfaces with different Data-Widths connected to the same Interconnect ({port.data_width} vs {data_width}).")

    return data_width

class AXIInterconnectPointToPoint(LiteXModule):
    """AXI point to point interconnect"""
    def __init__(self, master, slave):
        self.comb += master.connect(slave)

class AXIInterconnectShared(LiteXModule):
    """AXI shared interconnect

    interleave: AXIArbiter's interleaving mode; the shared bus then carries the masters' index in
    its upper ID bits, so the slaves' ID width must hold axi_interleaved_id_width(masters).
    """
    def __init__(self, masters, slaves, register=False, timeout_cycles=1e6, interleave=False):
        data_width = get_check_parameters(ports=masters + [s for _, s in slaves])
        adr_width = max([m.address_width for m in masters])
        id_width = max([m.id_width for m in masters])
        if interleave:
            id_width = axi_interleaved_id_width(masters)
            for _, s in slaves:
                if s.id_width < id_width:
                    raise ValueError("AXIInterconnectShared interleave mode: the slaves' ID width must "
                        "be at least {}.".format(id_width))
            shared = AXIInterface(data_width=data_width, address_width=adr_width, id_width=id_width)
            self.arbiter = AXIArbiter(masters, shared, interleave=True)
        else:
            shared = AXIInterface(data_width=data_width, address_width=adr_width, id_width=id_width)
            self.arbiter = AXIArbiter(masters, shared)
        self.decoder = AXIDecoder(shared, slaves)
        if timeout_cycles is not None:
            self.timeout = AXITimeout(shared, timeout_cycles)

class AXICrossbar(LiteXModule):
    """AXI crossbar

    MxN crossbar for M masters and N slaves.
    """
    def __init__(self, masters, slaves, register=False, timeout_cycles=1e6):
        data_width = get_check_parameters(ports=masters + [s for _, s in slaves])
        adr_width = max([m.address_width for m in masters])
        id_width = max([m.id_width for m in masters])
        matches, busses = zip(*slaves)
        access_m_s = [[AXIInterface(data_width=data_width, address_width=adr_width, id_width=id_width) for j in slaves] for i in masters]  # a[master][slave]
        access_s_m = list(zip(*access_m_s))  # a[slave][master]
        # Timeouts: one per slave, after its arbitration (waiting for another master is not a timeout) and
        # one per master for the accesses that are not decoded by any slave.
        if timeout_cycles is not None:
            self.timeout       = LiteXModule()
            self.timeout.error = Signal()
            errors             = []

        def add_timeout(interface):
            timeout = AXITimeout(interface, timeout_cycles)
            self.timeout.submodules += timeout
            errors.append(timeout.error)
            return interface

        def unmapped(adr):
            return reduce(or_, [match(adr) for match in matches]) == 0

        # Decode each master into its access row.
        for slaves, master in zip(access_m_s, masters):
            slaves = list(zip(matches, slaves))
            if timeout_cycles is not None:
                slaves.append((unmapped, add_timeout(AXIInterface(data_width=data_width, address_width=adr_width, id_width=id_width))))
            self.submodules += AXIDecoder(master, slaves, register)
        # Arbitrate each access column onto its slave.
        for masters, bus in zip(access_s_m, busses):
            if timeout_cycles is not None:
                slave = bus
                bus   = AXIInterface(data_width=data_width, address_width=adr_width, id_width=id_width)
                self.comb += bus.connect(slave)
                add_timeout(bus)
            self.submodules += AXIArbiter(masters, bus)
        if timeout_cycles is not None:
            self.comb += self.timeout.error.eq(reduce(or_, errors))
