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

from litex.build.generic_platform import *

from litex.soc.interconnect import stream
from litex.soc.interconnect.axi.axi_common import *
from litex.soc.interconnect.axi.axi_timeout import _AXITimeoutBase

# AXI-Lite Definition ------------------------------------------------------------------------------

def ax_lite_description(address_width):
    return [
        ("addr",  address_width),
        ("prot",  3), # *
    ]
    # * present for interconnect with others cores but not used by LiteX.

def w_lite_description(data_width):
    return [
        ("data", data_width),
        ("strb", data_width//8)
    ]

def b_lite_description():
    return [("resp", 2)]

def r_lite_description(data_width):
    return [
        ("resp", 2),
        ("data", data_width)
    ]

class AXILiteInterface:
    def __init__(self, data_width=32, address_width=32, addressing="byte", clock_domain="sys", name=None, bursting=False, mode="rw"):
        # Parameters checks.
        # ------------------
        if addressing != "byte":
            raise ValueError("AXI-Lite only supports byte addressing.")
        if bursting is not False:
            raise NotImplementedError("AXI-Lite does not support bursting")
        if mode not in ["rw", "r", "w"]:
            raise ValueError("Unsupported AXI-Lite mode: {}.".format(mode))

        # Parameters.
        # -----------
        self.data_width    = data_width
        self.address_width = address_width
        self.bursting      = bursting
        self.addressing    = addressing
        self.clock_domain  = clock_domain
        self.mode          = mode

        # Channels.
        # ---------
        self.aw = stream.Endpoint(ax_lite_description(address_width), name=name)
        self.w  = stream.Endpoint(w_lite_description(data_width),     name=name)
        self.b  = stream.Endpoint(b_lite_description(),               name=name)
        self.ar = stream.Endpoint(ax_lite_description(address_width), name=name)
        self.r  = stream.Endpoint(r_lite_description(data_width),     name=name)

    def get_ios(self, bus_name="wb"):
        subsignals = []
        for channel in ["aw", "w", "b", "ar", "r"]:
            for name in ["valid", "ready"]:
                subsignals.append(Subsignal(channel + name, Pins(1)))
            for name, width in getattr(self, channel).description.payload_layout:
                subsignals.append(Subsignal(channel + name, Pins(width)))
        ios = [(bus_name , 0) + tuple(subsignals)]
        return ios

    def connect_to_pads(self, pads, mode="master"):
        return connect_to_pads(self, pads, mode)

    def connect(self, slave, **kwargs):
        return connect_axi(self, slave, **kwargs)

    def layout_flat(self):
        return list(axi_layout_flat(self))

    def write(self, addr, data, strb=None):
        if strb is None:
            strb = 2**len(self.w.strb) - 1
        # aw + w
        yield self.aw.valid.eq(1)
        yield self.aw.addr.eq(addr)
        yield self.w.data.eq(data)
        yield self.w.valid.eq(1)
        yield self.w.strb.eq(strb)
        yield
        while not (yield self.aw.ready):
            yield
        yield self.aw.valid.eq(0)
        yield self.aw.addr.eq(0)
        while not (yield self.w.ready):
            yield
        yield self.w.valid.eq(0)
        yield self.w.strb.eq(0)
        # b
        yield self.b.ready.eq(1)
        while not (yield self.b.valid):
            yield
        resp = (yield self.b.resp)
        yield self.b.ready.eq(0)
        return resp

    def read(self, addr):
        # ar
        yield self.ar.valid.eq(1)
        yield self.ar.addr.eq(addr)
        yield
        while not (yield self.ar.ready):
            yield
        yield self.ar.valid.eq(0)
        # r
        yield self.r.ready.eq(1)
        while not (yield self.r.valid):
            yield
        data = (yield self.r.data)
        resp = (yield self.r.resp)
        yield self.r.ready.eq(0)
        return (data, resp)


# AXI-Lite Remapper --------------------------------------------------------------------------------

class AXILiteRemapper(LiteXModule):
    """
    AXI-Lite Remapper that supports sequential application of:
    - An initial origin offset and address mask.
    - Region-based remapping from specified source regions to destination regions.
    """
    def __init__(self, master, slave, origin=0, size=None, src_regions=None, dst_regions=None):
        # Parameters.
        # -----------
        src_regions = src_regions or []
        dst_regions = dst_regions or []
        if len(src_regions) != len(dst_regions):
            raise ValueError("AXI-Lite remapper source/destination region count mismatch.")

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

# AXI-Lite Offset ----------------------------------------------------------------------------------

class AXILiteOffset(LiteXModule):
    """Removes offset from AXI Lite addresses."""
    def __init__(self, master, slave, offset=0x00000000):

        # Address Mask and Shift.
        self.comb += master.connect(slave)
        self.comb += slave.aw.addr.eq(master.aw.addr - offset)
        self.comb += slave.ar.addr.eq(master.ar.addr - offset)

# AXI-Lite to Simple Bus ---------------------------------------------------------------------------

def axi_lite_to_simple(axi_lite, port_adr, port_dat_r=None, port_dat_w=None, port_re=None, port_we=None):
    """Connection of AXILite to simple bus with 1-cycle latency, such as CSR bus or Memory port"""
    bus_data_width = axi_lite.data_width
    adr_shift      = log2_int(bus_data_width//8)
    do_read        = Signal()
    do_write       = Signal()
    last_was_read  = Signal()

    assert (port_dat_w is not None) or (port_dat_r is not None)

    port_dat_r_latched = Signal(axi_lite.data_width)

    _aw_valid = axi_lite.aw.valid if port_dat_w is not None else C(0)
    _ar_valid = axi_lite.ar.valid if port_dat_r is not None else C(0)

    comb = []
    if port_dat_w is not None:
        comb.append(port_dat_w.eq(axi_lite.w.data))
    if port_we is not None:
        if len(port_we) > 1:
            for i in range(len(port_we)):
                comb.append(port_we[i].eq(axi_lite.w.valid & axi_lite.w.ready & axi_lite.w.strb[i]))
        else:
            comb.append(port_we.eq(axi_lite.w.valid & axi_lite.w.ready & (axi_lite.w.strb != 0)))

    if port_re is not None:
        comb.append(port_re.eq(axi_lite.ar.valid & axi_lite.ar.ready))

    port_adr_reg = Signal(len(port_adr))

    fsm = FSM()
    fsm.act("START-TRANSACTION",
        # If the last access was a read, do a write, and vice versa.
        If(_aw_valid & _ar_valid,
            do_write.eq(last_was_read),
            do_read.eq(~last_was_read),
        ).Else(
            do_write.eq(_aw_valid),
            do_read.eq(_ar_valid),
        ),
        # Start reading/writing immediately not to waste a cycle. Only accept commands the
        # underlying port can serve: asserting ready for an absent direction completed the
        # handshake, dropped the access and deadlocked the master waiting for a response.
        axi_lite.aw.ready.eq((last_was_read  | ~_ar_valid) if port_dat_w is not None else 0),
        axi_lite.ar.ready.eq((~last_was_read | ~_aw_valid) if port_dat_r is not None else 0),
    )

    if port_dat_r is not None:
        fsm.act("START-TRANSACTION",
            If(do_read,
                port_adr.eq(axi_lite.ar.addr[adr_shift:]),
                NextState("LATCH-READ-RESPONSE"),
            )
        )
        fsm.act("LATCH-READ-RESPONSE",
            NextValue(last_was_read, 1),
            axi_lite.r.data.eq(port_dat_r),
            axi_lite.r.resp.eq(RESP_OKAY),
            axi_lite.r.valid.eq(1),
            If(axi_lite.r.ready,
                NextState("START-TRANSACTION")
            ).Else(
                NextValue(port_dat_r_latched, port_dat_r),
                NextState("SEND-READ-RESPONSE")
            )
        )
        fsm.act("SEND-READ-RESPONSE",
            # As long as we have correct address port.dat_r will be valid.
            axi_lite.r.data.eq(port_dat_r_latched),
            axi_lite.r.resp.eq(RESP_OKAY),
            axi_lite.r.valid.eq(1),
            If(axi_lite.r.ready,
                NextState("START-TRANSACTION")
            )
        )

    if port_dat_w is not None:
        fsm.act("START-TRANSACTION",
            If(do_write,
                port_adr.eq(axi_lite.aw.addr[adr_shift:]),
                If(axi_lite.w.valid,
                    axi_lite.w.ready.eq(1),
                    NextState("SEND-WRITE-RESPONSE")
                ).Else(
                    # write data is not yet available - register the address
                    # and wait until the master provides the data
                    NextValue(port_adr_reg, port_adr),
                    NextState("WAIT-FOR-WRITE-DATA")
                )
            )
        )
        fsm.act("WAIT-FOR-WRITE-DATA",
            port_adr.eq(port_adr_reg),
            If(axi_lite.w.valid,
                axi_lite.w.ready.eq(1),
                NextState("SEND-WRITE-RESPONSE")
            )
        )
        fsm.act("SEND-WRITE-RESPONSE",
            NextValue(last_was_read, 0),
            axi_lite.b.valid.eq(1),
            axi_lite.b.resp.eq(RESP_OKAY),
            If(axi_lite.b.ready,
                NextState("START-TRANSACTION")
            )
        )
    return fsm, comb

# AXI-Lite SRAM ------------------------------------------------------------------------------------

class AXILiteSRAM(LiteXModule):
    autocsr_exclude = {"mem"}
    def __init__(self, mem_or_size, read_only=None, write_only=None, init=None, bus=None, name=None):
        if read_only:
            mode = "r"
        elif write_only:
            mode = "w"
        else:
            mode = "rw"
        if bus is None:
            bus = AXILiteInterface(mode=mode)
        else:
            bus.mode = mode
        self.bus = bus

        bus_data_width = len(self.bus.r.data)
        if isinstance(mem_or_size, Memory):
            assert(mem_or_size.width <= bus_data_width)
            self.mem = mem_or_size
        else:
            self.mem = Memory(bus_data_width, mem_or_size//(bus_data_width//8), init=init, name=name)

        if read_only is None:
            if hasattr(self.mem, "bus_read_only"):
                read_only = self.mem.bus_read_only
            else:
                read_only = False
        if not read_only and (self.mem.width % 8):
            raise ValueError("Writable AXI-Lite SRAM memory width must be a multiple of 8 bits.")

        # # #

        # Create memory port
        port = self.mem.get_port(
            write_capable  = not read_only,
            we_granularity = 8,
            mode           = READ_FIRST if read_only else WRITE_FIRST,
        )
        self.specials += self.mem, port

        # Generate write enable signal
        if not read_only:
            self.comb += port.dat_w.eq(self.bus.w.data),
            self.comb += [port.we[i].eq(self.bus.w.valid & self.bus.w.ready & self.bus.w.strb[i])
                for i in range(self.mem.width//8)]

        # Transaction logic
        fsm, comb = axi_lite_to_simple(
            axi_lite   = self.bus,
            port_adr   = port.adr,
            port_dat_r = port.dat_r if not write_only else None,
            port_dat_w = port.dat_w if not read_only else None,
            port_we    = port.we if not read_only else None)
        self.submodules.fsm = fsm
        self.comb += comb

# AXI-Lite Data-Width Converter --------------------------------------------------------------------

class _AXILiteDownConverterWrite(LiteXModule):
    def __init__(self, master, slave):
        assert isinstance(master, AXILiteInterface) and isinstance(slave, AXILiteInterface)
        dw_from      = len(master.w.data)
        dw_to        = len(slave.w.data)
        ratio        = dw_from//dw_to

        skip         = Signal()
        aw_valid     = Signal()
        w_valid      = Signal()
        counter      = Signal(max=ratio)
        aw_ready     = Signal()
        w_ready      = Signal()
        resp         = Signal.like(master.b.resp)

        # # #

        # Data path
        self.comb += [
            slave.aw.addr.eq(master.aw.addr + counter*(dw_to//8)),
            Case(counter, {i: slave.w.data.eq(master.w.data[i*dw_to:]) for i in range(ratio)}),
            Case(counter, {i: slave.w.strb.eq(master.w.strb[i*dw_to//8:]) for i in range(ratio)}),
            aw_valid.eq(~skip & ~aw_ready),
            w_valid.eq(~skip & ~w_ready),
            master.b.resp.eq(resp),
        ]

        # Control Path
        self.fsm = fsm = ResetInserter()(FSM(reset_state="IDLE"))
        # Reset the converter state if master breaks a request, we can do that as
        # aw.valid and w.valid are kept high in CONVERT and RESPOND-SLAVE, and
        # acknowledged only when moving to RESPOND-MASTER, and then b.valid is 1.
        self.comb += fsm.reset.eq(~((master.aw.valid | master.w.valid) | master.b.valid))

        fsm.act("IDLE",
            NextValue(counter, 0),
            NextValue(resp, RESP_OKAY),
            If(master.aw.valid & master.w.valid,
                NextState("CONVERT")
            )
        )
        fsm.act("CONVERT",
            skip.eq(slave.w.strb == 0),
            slave.aw.valid.eq(aw_valid),
            slave.w.valid.eq(w_valid),
            If(aw_valid & slave.aw.ready,
                NextValue(aw_ready, 1)
            ),
            If(w_valid & slave.w.ready,
                NextValue(w_ready, 1)
            ),
            # When skipping, we just increment the counter.
            If(skip,
                NextValue(counter, counter + 1),
                # Corner-case: when the last word is being skipped, we must send the response.
                If(counter == (ratio - 1),
                    master.aw.ready.eq(1),
                    master.w.ready.eq(1),
                    NextState("RESPOND-MASTER")
                )
            # Write current word and wait for write response.
            ).Elif(((aw_valid & slave.aw.ready) | aw_ready) & ((w_valid & slave.w.ready) | w_ready),
                NextState("RESPOND-SLAVE")
            )
        )
        fsm.act("RESPOND-SLAVE",
            NextValue(aw_ready, 0),
            NextValue(w_ready, 0),
            If(slave.b.valid,
                slave.b.ready.eq(1),
                # Errors are sticky, so the first one is always sent.
                If((resp == RESP_OKAY) & (slave.b.resp != RESP_OKAY),
                    NextValue(resp, slave.b.resp)
                ),
                If(counter == (ratio - 1),
                    master.aw.ready.eq(1),
                    master.w.ready.eq(1),
                    NextState("RESPOND-MASTER")
                ).Else(
                    NextValue(counter, counter + 1),
                    NextState("CONVERT")
                )
            )
        )
        fsm.act("RESPOND-MASTER",
            NextValue(aw_ready, 0),
            NextValue(w_ready, 0),
            master.b.valid.eq(1),
            If(master.b.ready,
                NextState("IDLE")
            )
        )

class _AXILiteDownConverterRead(LiteXModule):
    def __init__(self, master, slave):
        assert isinstance(master, AXILiteInterface) and isinstance(slave, AXILiteInterface)
        dw_from      = len(master.r.data)
        dw_to        = len(slave.r.data)
        ratio        = dw_from//dw_to

        skip         = Signal()
        counter      = Signal(max=ratio)
        resp         = Signal.like(master.r.resp)

        # # #

        # Data path
        # Shift the data word
        r_data = Signal(dw_from, reset_less=True)
        self.sync += If(slave.r.ready, r_data.eq(master.r.data))
        self.comb += master.r.data.eq(Cat(r_data[dw_to:], slave.r.data))
        # Connect address, resp
        self.comb += [
            slave.ar.addr.eq(master.ar.addr + counter*(dw_to//8)),
            master.r.resp.eq(resp),
        ]

        # Control Path
        self.fsm = fsm = ResetInserter()(FSM(reset_state="IDLE"))
        # Reset the converter state if master breaks a request, we can do that as
        # ar.valid is high in CONVERT and RESPOND-SLAVE, and r.valid in RESPOND-MASTER.
        self.comb += fsm.reset.eq(~(master.ar.valid | master.r.valid))

        fsm.act("IDLE",
            NextValue(counter, 0),
            NextValue(resp, RESP_OKAY),
            If(master.ar.valid,
                NextState("CONVERT")
            )
        )
        fsm.act("CONVERT",
            slave.ar.valid.eq(1),
            If(slave.ar.ready,
                NextState("RESPOND-SLAVE")
            )
        )
        fsm.act("RESPOND-SLAVE",
            If(slave.r.valid,
                # Errors are sticky, so the first one is always sent.
                If((resp == RESP_OKAY) & (slave.r.resp != RESP_OKAY),
                    NextValue(resp, slave.r.resp)
                ),
                # On last word acknowledge ar and hold slave.r.valid until we get master.r.ready.
                If(counter == (ratio - 1),
                    master.ar.ready.eq(1),
                    NextState("RESPOND-MASTER")
                # Acknowledge the response and continue conversion.
                ).Else(
                    slave.r.ready.eq(1),
                    NextValue(counter, counter + 1),
                    NextState("CONVERT")
                )
            )
        )
        fsm.act("RESPOND-MASTER",
            master.r.valid.eq(1),
            If(master.r.ready,
                slave.r.ready.eq(1),
                NextState("IDLE")
            )
        )

class AXILiteDownConverter(LiteXModule):
    def __init__(self, master, slave):
        self.write = _AXILiteDownConverterWrite(master, slave)
        self.read  = _AXILiteDownConverterRead(master, slave)

class AXILiteUpConverter(LiteXModule):
    # TODO: we could try joining multiple master accesses into single slave access would require
    # checking if address changes and a way to flush on single access
    def __init__(self, master, slave):
        assert isinstance(master, AXILiteInterface) and isinstance(slave, AXILiteInterface)
        dw_from      = len(master.r.data)
        dw_to        = len(slave.r.data)
        ratio        = dw_to//dw_from
        master_align = log2_int(master.data_width//8)
        slave_align  = log2_int(slave.data_width//8)

        lane_bits = log2_int(ratio)
        wr_word   = Signal(lane_bits)
        rd_word   = Signal(lane_bits)

        # # #

        # Lanes of the accepted commands waiting for their write data/read response: the address
        # channels can already present the next command.
        self.wr_lanes = wr_lanes = stream.SyncFIFO([("lane", lane_bits)], 16)
        self.rd_lanes = rd_lanes = stream.SyncFIFO([("lane", lane_bits)], 16)

        aw_lane = master.aw.addr[master_align:slave_align]
        ar_lane = master.ar.addr[master_align:slave_align]

        self.comb += master.connect(slave, omit={"addr", "strb", "data", "valid", "ready"})

        # Write Command/Data.
        # Data completed before its command is accepted: hold the next ones, their lane is not known.
        aw_done = Signal()
        w_done  = Signal()
        w_ahead = Signal()
        w_ready = Signal()
        self.comb += [
            slave.aw.valid.eq(master.aw.valid & wr_lanes.sink.ready),
            master.aw.ready.eq(slave.aw.ready & wr_lanes.sink.ready),
            aw_done.eq(master.aw.valid & master.aw.ready),

            w_ready.eq(wr_lanes.source.valid | (slave.aw.valid & ~w_ahead)),
            slave.w.valid.eq(master.w.valid & w_ready),
            master.w.ready.eq(slave.w.ready & w_ready),
            w_done.eq(master.w.valid & master.w.ready),

            wr_word.eq(Mux(wr_lanes.source.valid, wr_lanes.source.lane, aw_lane)),
            wr_lanes.sink.lane.eq(aw_lane),
            wr_lanes.sink.valid.eq(aw_done & ~w_ahead & (wr_lanes.source.valid | ~w_done)),
            wr_lanes.source.ready.eq(w_done),
        ]
        self.sync += [
            If(aw_done,
                w_ahead.eq(0)
            ).Elif(w_done & ~wr_lanes.source.valid,
                w_ahead.eq(1)
            )
        ]

        # Write Response.
        self.comb += [
            master.b.valid.eq(slave.b.valid),
            slave.b.ready.eq(master.b.ready),
        ]

        # Read Command/Response (a response can come in the same cycle as its command).
        ar_done = Signal()
        r_done  = Signal()
        self.comb += [
            slave.ar.valid.eq(master.ar.valid & rd_lanes.sink.ready),
            master.ar.ready.eq(slave.ar.ready & rd_lanes.sink.ready),
            ar_done.eq(master.ar.valid & master.ar.ready),

            master.r.valid.eq(slave.r.valid),
            slave.r.ready.eq(master.r.ready),
            r_done.eq(master.r.valid & master.r.ready),

            rd_word.eq(Mux(rd_lanes.source.valid, rd_lanes.source.lane, ar_lane)),
            rd_lanes.sink.lane.eq(ar_lane),
            rd_lanes.sink.valid.eq(ar_done & (rd_lanes.source.valid | ~r_done)),
            rd_lanes.source.ready.eq(r_done),
        ]

        # Address
        self.comb += [
            slave.aw.addr[slave_align:].eq(master.aw.addr[slave_align:]),
            slave.ar.addr[slave_align:].eq(master.ar.addr[slave_align:]),
        ]

        # Data path
        wr_cases, rd_cases = {}, {}
        for i in range(ratio):
            strb_from = i     * dw_from//8
            strb_to   = (i+1) * dw_from//8
            data_from = i     * dw_from
            data_to   = (i+1) * dw_from
            wr_cases[i] = [
                slave.w.strb[strb_from:strb_to].eq(master.w.strb),
                slave.w.data[data_from:data_to].eq(master.w.data),
            ]
            rd_cases[i] = [
                master.r.data.eq(slave.r.data[data_from:data_to]),
            ]

        self.comb += Case(wr_word, wr_cases)
        self.comb += Case(rd_word, rd_cases)

class AXILiteConverter(LiteXModule):
    """AXILite data width converter"""
    def __init__(self, master, slave):
        self.master = master
        self.slave = slave

        # # #

        dw_from = len(master.r.data)
        dw_to   = len(slave.r.data)
        ratio   = dw_from/dw_to

        if ratio > 1:
            self.submodules += AXILiteDownConverter(master, slave)
        elif ratio < 1:
            self.submodules += AXILiteUpConverter(master, slave)
        else:
            self.comb += master.connect(slave)

# AXI-Lite Clock Domain Crossing -------------------------------------------------------------------

class AXILiteClockDomainCrossing(LiteXModule):
    """AXILite Clock Domain Crossing"""
    def __init__(self, master, slave, cd_from="sys", cd_to="sys"):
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
            # Write.
            aw_cdc = stream.ClockDomainCrossing(master.aw.description, cd_from,   cd_to)
            w_cdc  = stream.ClockDomainCrossing(master.w.description,  cd_from,   cd_to)
            b_cdc  = stream.ClockDomainCrossing(master.b.description,    cd_to, cd_from)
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
            ar_cdc = stream.ClockDomainCrossing(master.ar.description, cd_from,   cd_to)
            r_cdc  = stream.ClockDomainCrossing(master.r.description,    cd_to, cd_from)
            self.submodules += ar_cdc, r_cdc
            self.comb += [
                master.ar.connect(ar_cdc.sink),
                ar_cdc.source.connect(slave.ar),
                slave.r.connect(r_cdc.sink),
                r_cdc.source.connect(master.r),
            ]

# AXI-Lite Timeout ---------------------------------------------------------------------------------

class AXILiteTimeout(_AXITimeoutBase):
    """Protect master against slave timeouts (master _has_ to respond correctly)"""
    def __init__(self, master, cycles):
        _AXITimeoutBase.__init__(self, master, cycles, axi_full=False)

# AXI-Lite Interconnect Components -----------------------------------------------------------------

class _AXILiteRequestCounter(LiteXModule):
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

class AXILiteArbiter(LiteXModule):
    """AXI Lite arbiter

    Arbitrate between master interfaces and connect one to the target. New master will not be
    selected until all requests have been responded to. Arbitration for write and read channels is
    done separately.
    """
    def __init__(self, masters, target):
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
            self.wr_lock = wr_lock = _AXILiteRequestCounter(
                request  = target.aw.valid & target.aw.ready,
                response = target.b.valid  & target.b.ready
            )
        if len(read_masters):
            self.rd_lock = rd_lock = _AXILiteRequestCounter(
                request  = target.ar.valid & target.ar.ready,
                response = target.r.valid  & target.r.ready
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

class AXILiteDecoder(LiteXModule):
    """AXI Lite decoder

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
            "write": _AXILiteRequestCounter(
                request  = master.aw.valid & master.aw.ready,
                response = master.b.valid & master.b.ready,
            ),
            "read": _AXILiteRequestCounter(
                request  = master.ar.valid & master.ar.ready,
                response = master.r.valid & master.r.ready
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

        # Write datas have no address: they belong to the oldest command with incomplete datas. Only
        # present them once this command is known: accepted (w_pending > 0) or being presented
        # (w_pending = 0). Datas completed before their command is accepted (w_pending = -1) block the
        # next ones: these could otherwise be offered to the wrong slave.
        w_pending = Signal((10, True))
        w_allowed = Signal()
        self.sync += w_pending.eq(w_pending +
            (master.aw.valid & master.aw.ready) -
            (master.w.valid  & master.w.ready)
        )
        self.comb += w_allowed.eq((w_pending > 0) |
            ((w_pending == 0) & master.aw.valid & cmd_allowed["write"]))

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
                        if channel == "w":
                            src = src & w_allowed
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
                    if channel == "w":
                        mask = mask & Replicate(w_allowed, len(dst))
                    masked.append(src & mask)
                if len(masked) > 0:
                    self.comb += dst.eq(reduce(or_, masked))

# AXI-Lite Interconnect ----------------------------------------------------------------------------

def get_check_parameters(ports):
    # FIXME: Add adr_width check.

    # Data-Width.
    data_width = ports[0].data_width
    if len(ports) > 1:
        for port in ports[1:]:
            if port.data_width != data_width:
                raise ValueError(f"AXI-Lite Interfaces with different Data-Widths connected to the same Interconnect ({port.data_width} vs {data_width}).")

    return data_width

class AXILiteInterconnectPointToPoint(LiteXModule):
    """AXI Lite point to point interconnect"""
    def __init__(self, master, slave):
        self.comb += master.connect(slave)

class AXILiteInterconnectShared(LiteXModule):
    """AXI Lite shared interconnect"""
    def __init__(self, masters, slaves, register=False, timeout_cycles=1e6):
        data_width = get_check_parameters(ports=masters + [s for _, s in slaves])
        adr_width = max([m.address_width for m in masters])
        shared = AXILiteInterface(data_width=data_width, address_width=adr_width)
        self.arbiter = AXILiteArbiter(masters, shared)
        self.decoder = AXILiteDecoder(shared, slaves)
        if timeout_cycles is not None:
            self.timeout = AXILiteTimeout(shared, timeout_cycles)

class AXILiteCrossbar(LiteXModule):
    """AXI Lite crossbar

    MxN crossbar for M masters and N slaves.
    """
    def __init__(self, masters, slaves, register=False, timeout_cycles=1e6):
        data_width = get_check_parameters(ports=masters + [s for _, s in slaves])
        adr_width = max([m.address_width for m in masters])
        matches, busses = zip(*slaves)
        access_m_s = [[AXILiteInterface(data_width=data_width, address_width=adr_width) for j in slaves] for i in masters]  # a[master][slave]
        access_s_m = list(zip(*access_m_s))  # a[slave][master]
        # Timeouts: one per slave, after its arbitration (waiting for another master is not a timeout) and
        # one per master for the accesses that are not decoded by any slave.
        if timeout_cycles is not None:
            self.timeout       = LiteXModule()
            self.timeout.error = Signal()
            errors             = []

        def add_timeout(interface):
            timeout = AXILiteTimeout(interface, timeout_cycles)
            self.timeout.submodules += timeout
            errors.append(timeout.error)
            return interface

        def unmapped(adr):
            return reduce(or_, [match(adr) for match in matches]) == 0

        # Decode each master into its access row.
        for slaves, master in zip(access_m_s, masters):
            slaves = list(zip(matches, slaves))
            if timeout_cycles is not None:
                slaves.append((unmapped, add_timeout(AXILiteInterface(data_width=data_width, address_width=adr_width))))
            self.submodules += AXILiteDecoder(master, slaves, register)
        # Arbitrate each access column onto its slave.
        for masters, bus in zip(access_s_m, busses):
            if timeout_cycles is not None:
                slave = bus
                bus   = AXILiteInterface(data_width=data_width, address_width=adr_width)
                self.comb += bus.connect(slave)
                add_timeout(bus)
            self.submodules += AXILiteArbiter(masters, bus)
        if timeout_cycles is not None:
            self.comb += self.timeout.error.eq(reduce(or_, errors))
