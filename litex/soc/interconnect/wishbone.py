#
# This file is part of LiteX.
#
# Copyright (c) 2015 Sebastien Bourdeauducq <sb@m-labs.hk>
# Copyright (c) 2015-2020 Florent Kermarrec <florent@enjoy-digital.fr>
# Copyright (c) 2018 Tim 'mithro' Ansell <me@mith.ro>
# Copyright (c) 2022 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: BSD-2-Clause

"""Wishbone Classic support for LiteX (Standard HandShaking/Synchronous Feedback)"""

from math import log2

from functools import reduce
from operator import or_

from migen import *
from migen.genlib import roundrobin
from migen.genlib.record import *

from litex.gen import *
from litex.gen.genlib.misc import split, displacer, chooser, WaitTimer

from litex.build.generic_platform import *

from litex.soc.interconnect import csr, csr_bus, stream

# Wishbone Definition ------------------------------------------------------------------------------

_layout = [
    ("adr",    "adr_width", DIR_M_TO_S),
    ("dat_w", "data_width", DIR_M_TO_S),
    ("dat_r", "data_width", DIR_S_TO_M),
    ("sel",    "sel_width", DIR_M_TO_S),
    ("cyc",              1, DIR_M_TO_S),
    ("stb",              1, DIR_M_TO_S),
    ("ack",              1, DIR_S_TO_M),
    ("we",               1, DIR_M_TO_S),
    ("cti",              3, DIR_M_TO_S),
    ("bte",              2, DIR_M_TO_S),
    ("err",              1, DIR_S_TO_M)
]

CTI_BURST_NONE         = 0b000
CTI_BURST_CONSTANT     = 0b001
CTI_BURST_INCREMENTING = 0b010
CTI_BURST_END          = 0b111


class Interface(Record):
    def __init__(self, data_width=32, adr_width=30, bursting=False, addressing="word", mode="rw", **kwargs):
        if addressing not in ["word", "byte"]:
            raise ValueError("Unsupported Wishbone addressing: {}.".format(addressing))
        if mode not in ["rw", "r", "w"]:
            raise ValueError("Unsupported Wishbone mode: {}.".format(mode))
        self.data_width = data_width
        if kwargs.get("address_width", False):
            # FIXME: Improve or switch Wishbone to byte addressing instead of word addressing.
            adr_width = kwargs["address_width"] - int(log2(data_width//8))
        self.adr_width     = adr_width + (int(log2(data_width//8)) if (addressing == "byte") else 0)
        self.address_width = adr_width + (0 if (addressing == "byte") else int(log2(data_width//8)))
        self.bursting      = bursting
        self.addressing    = addressing
        self.mode          = mode
        Record.__init__(self, set_layout_parameters(_layout,
            adr_width  = self.adr_width,
            data_width = self.data_width,
            sel_width  = self.data_width//8,
        ))
        self.adr.reset_less   = True
        self.dat_w.reset_less = True
        self.dat_r.reset_less = True
        self.sel.reset_less   = True

    @staticmethod
    def like(other):
        return Interface(
            data_width    = other.data_width,
            address_width = other.address_width,
            bursting      = other.bursting,
            addressing    = other.addressing,
            mode          = other.mode,
        )

    def _do_transaction(self):
        yield self.cyc.eq(1)
        yield self.stb.eq(1)
        yield
        while not (yield self.ack):
            yield
        yield self.cyc.eq(0)
        yield self.stb.eq(0)

    def write(self, adr, dat, sel=None, cti=None, bte=None):
        if sel is None:
            sel = 2**len(self.sel) - 1
        yield self.adr.eq(adr)
        yield self.dat_w.eq(dat)
        yield self.sel.eq(sel)
        if cti is not None:
            yield self.cti.eq(cti)
        if bte is not None:
            yield self.bte.eq(bte)
        yield self.we.eq(1)
        yield from self._do_transaction()
        if (yield self.err):
            raise ValueError("bus error")

    def read(self, adr, cti=None, bte=None):
        yield self.adr.eq(adr)
        yield self.we.eq(0)
        if cti is not None:
            yield self.cti.eq(cti)
        if bte is not None:
            yield self.bte.eq(bte)
        yield from self._do_transaction()
        if (yield self.err):
            raise ValueError("bus error")
        return (yield self.dat_r)

    def get_ios(self, bus_name="wb"):
        subsignals = []
        for name, width, direction in self.layout:
            subsignals.append(Subsignal(name, Pins(width)))
        ios = [(bus_name , 0) + tuple(subsignals)]
        return ios

    def connect_to_pads(self, pads, mode="master"):
        if mode not in ["slave", "master"]:
            raise ValueError("Unsupported Wishbone pads mode: {}.".format(mode))
        r = []
        for name, width, direction in self.layout:
            sig  = getattr(self, name)
            pad  = getattr(pads, name)
            if mode == "master":
                if direction == DIR_M_TO_S:
                    r.append(pad.eq(sig))
                else:
                    r.append(sig.eq(pad))
            else:
                if direction == DIR_S_TO_M:
                    r.append(pad.eq(sig))
                else:
                    r.append(sig.eq(pad))
        return r

# Wishbone Remapper --------------------------------------------------------------------------------

class Remapper(Module):
    """
    Wishbone Remapper that supports sequential application of:
    - An initial origin offset and address mask.
    - Region-based remapping from specified source regions to destination regions.
    This allows for an initial origin remap followed by more complex/specific region-based remapping.
    """
    def __init__(self, master, slave, origin=0, size=None, src_regions=None, dst_regions=None):
        # Parameters.
        # -----------
        src_regions = src_regions or []
        dst_regions = dst_regions or []
        if master.addressing != slave.addressing:
            raise ValueError("Wishbone master/slave addressing mismatch.")
        if len(src_regions) != len(dst_regions):
            raise ValueError("Wishbone remapper source/destination region count mismatch.")

        # Master to Slave.
        # ----------------
        self.comb += master.connect(slave)

        # Origin Remapping.
        # -----------------
        # Compute Address Mask.
        if size is None:
            size = 2**master.address_width
        log2_size = int(log2(size))
        if master.addressing == "word":
            log2_size -=  int(log2(len(master.dat_w)//8))
            origin    >>= int(log2(len(master.dat_w)//8))
        adr_mask  = 2**log2_size - 1
        # Apply Address Origin/Mask Remapping.
        adr_remap = (origin | (master.adr & adr_mask))
        self.comb += slave.adr.eq(adr_remap)

        # Regions Remapping.
        # ------------------
        # Compute Address Shift.
        adr_shift = {
            "byte" : 0,
            "word" : int(log2(len(master.dat_w)//8)),
        }[master.addressing]
        # Apply Address Regions Remapping.
        for src_region, dst_region in zip(src_regions, dst_regions):
            src_adr = Signal(len(master.adr) + adr_shift + 1)
            dst_adr = Signal(len(master.adr) + adr_shift + 1)
            active  = Signal()
            self.comb += [
                src_adr.eq(adr_remap << adr_shift),
                dst_adr.eq(dst_region.origin + src_adr - src_region.origin),
                active.eq((src_adr >= src_region.origin) & (src_adr < (src_region.origin + src_region.size))),
                If(active, slave.adr.eq(dst_adr >> adr_shift))
            ]

# Wishbone Offset --------------------------------------------------------------------------------

class Offset(Module):
    """Removes offset from Wishbone addresses."""
    def __init__(self, master, slave, offset=0x00000000):
        # Parameters.
        # -----------
        if master.addressing != slave.addressing:
            raise ValueError("Wishbone master/slave addressing mismatch.")

        # Master to Slave.
        # ----------------
        self.comb += master.connect(slave)

        # Origin Remapping.
        # -----------------
        if master.addressing == "word":
            offset    >>= int(log2(len(master.dat_w)//8))
        # Apply Address Origin/Mask Remapping.
        self.comb += slave.adr.eq(master.adr - offset)

# Wishbone Clock Domain Crossing -------------------------------------------------------------------

class ClockDomainCrossing(LiteXModule):
    def __init__(self, master, slave, cd_from="sys", cd_to="sys"):
        assert isinstance(master, Interface)
        assert isinstance(slave,  Interface)
        assert len(master.adr)   == len(slave.adr)
        assert len(master.dat_w) == len(slave.dat_w)
        assert len(master.dat_r) == len(slave.dat_r)
        assert len(master.sel)   == len(slave.sel)
        assert len(master.cti)   == len(slave.cti)
        assert len(master.bte)   == len(slave.bte)

        # Same Clock Domain, direct connection.
        if cd_from == cd_to:
            self.comb += master.connect(slave)
            return

        # # #

        request_layout = [
            ("adr",   len(master.adr)),
            ("dat_w", len(master.dat_w)),
            ("sel",   len(master.sel)),
            ("we",    1),
            ("cti",   len(master.cti)),
            ("bte",   len(master.bte)),
        ]
        response_layout = [
            ("dat_r", len(master.dat_r)),
            ("err",   1),
        ]

        request_cdc  = stream.ClockDomainCrossing(request_layout,  cd_from, cd_to)
        response_cdc = stream.ClockDomainCrossing(response_layout, cd_to,   cd_from)
        self.submodules += request_cdc, response_cdc

        # Master side.
        master_active = Signal()
        master_fsm = ClockDomainsRenamer(cd_from)(FSM(reset_state="IDLE"))
        self.submodules.master_fsm = master_fsm

        self.comb += [
            master_active.eq(master.cyc & master.stb),
            request_cdc.sink.adr.eq(master.adr),
            request_cdc.sink.dat_w.eq(master.dat_w),
            request_cdc.sink.sel.eq(master.sel),
            request_cdc.sink.we.eq(master.we),
            request_cdc.sink.cti.eq(master.cti),
            request_cdc.sink.bte.eq(master.bte),
        ]

        master_fsm.act("IDLE",
            request_cdc.sink.valid.eq(master_active),
            If(request_cdc.sink.valid & request_cdc.sink.ready,
                NextState("WAIT-RESPONSE")
            )
        )
        master_fsm.act("WAIT-RESPONSE",
            master.dat_r.eq(response_cdc.source.dat_r),
            master.ack.eq(response_cdc.source.valid & master_active & ~response_cdc.source.err),
            master.err.eq(response_cdc.source.valid & master_active &  response_cdc.source.err),
            response_cdc.source.ready.eq(1),
            If(response_cdc.source.valid,
                NextState("IDLE")
            ).Elif(~master_active,
                NextState("DISCARD-RESPONSE")
            )
        )
        master_fsm.act("DISCARD-RESPONSE",
            response_cdc.source.ready.eq(1),
            If(response_cdc.source.valid,
                NextState("IDLE")
            )
        )

        # Slave side.
        request     = Record(request_layout)
        response    = Record(response_layout)
        slave_fsm   = ClockDomainsRenamer(cd_to)(FSM(reset_state="IDLE"))
        self.submodules.slave_fsm = slave_fsm

        self.comb += [
            slave.adr.eq(request.adr),
            slave.dat_w.eq(request.dat_w),
            slave.sel.eq(request.sel),
            slave.we.eq(request.we),
            slave.cti.eq(request.cti),
            slave.bte.eq(request.bte),
            response_cdc.sink.dat_r.eq(response.dat_r),
            response_cdc.sink.err.eq(response.err),
        ]

        slave_fsm.act("IDLE",
            request_cdc.source.ready.eq(1),
            If(request_cdc.source.valid,
                NextValue(request.adr,   request_cdc.source.adr),
                NextValue(request.dat_w, request_cdc.source.dat_w),
                NextValue(request.sel,   request_cdc.source.sel),
                NextValue(request.we,    request_cdc.source.we),
                NextValue(request.cti,   request_cdc.source.cti),
                NextValue(request.bte,   request_cdc.source.bte),
                NextState("ACCESS")
            )
        )
        slave_fsm.act("ACCESS",
            slave.cyc.eq(1),
            slave.stb.eq(1),
            If(slave.ack | slave.err,
                NextValue(response.dat_r, slave.dat_r),
                NextValue(response.err,   slave.err),
                NextState("RESPOND")
            )
        )
        slave_fsm.act("RESPOND",
            response_cdc.sink.valid.eq(1),
            If(response_cdc.sink.ready,
                NextState("IDLE")
            )
        )

# Wishbone Timeout ---------------------------------------------------------------------------------

class Timeout(LiteXModule):
    def __init__(self, master, cycles):
        self.error = Signal()

        # # #

        timer = WaitTimer(cycles)
        self.submodules += timer
        self.comb += [
            timer.wait.eq(master.stb & master.cyc & ~master.ack),
            If(timer.done,
                master.dat_r.eq((2**len(master.dat_w))-1),
                master.ack.eq(1),
                self.error.eq(1)
            )
        ]

# Wishbone Interconnect ----------------------------------------------------------------------------

def get_check_parameters(ports):
    # FIXME: Add adr_width check.

    # Data-Width.
    data_width = ports[0].data_width
    if len(ports) > 1:
        for port in ports[1:]:
            if port.data_width != data_width:
                raise ValueError(f"Wishbone Interfaces with different Data-Widths connected to the same Interconnect ({port.data_width} vs {data_width}).")

    # Addressing. Arbiter/Decoder copy adr bit-for-bit, so mixing word/byte-addressed Interfaces
    # would silently mis-route accesses.
    addressing = ports[0].addressing
    if len(ports) > 1:
        for port in ports[1:]:
            if port.addressing != addressing:
                raise ValueError(f"Wishbone Interfaces with different Addressings connected to the same Interconnect ({port.addressing} vs {addressing}).")

    return data_width, addressing

class InterconnectPointToPoint(LiteXModule):
    def __init__(self, master, slave):
        self.comb += master.connect(slave)


class Arbiter(LiteXModule):
    def __init__(self, masters=None, target=None, controllers=None, mode="cycle"):
        assert target is not None
        assert (masters is not None) or (controllers is not None)
        if controllers is not None:
            masters = controllers

        if mode == "cycle":
            self.rr = roundrobin.RoundRobin(len(masters))
        elif mode == "transaction":
            self.rr = roundrobin.RoundRobin(len(masters), roundrobin.SP_CE)
            cycs = Array(m.cyc for m in masters)
            self.comb += self.rr.ce.eq(target.ack | target.err | ~cycs[self.rr.grant])
        else:
            raise ValueError(f"Unsupported Wishbone Arbiter mode: {mode}.")

        # mux master->slave signals
        for name, size, direction in _layout:
            if direction == DIR_M_TO_S:
                choices = Array(getattr(m, name) for m in masters)
                self.comb += getattr(target, name).eq(choices[self.rr.grant])

        # connect slave->master signals
        for name, size, direction in _layout:
            if direction == DIR_S_TO_M:
                source = getattr(target, name)
                for i, m in enumerate(masters):
                    dest = getattr(m, name)
                    if name == "ack" or name == "err":
                        self.comb += dest.eq(source & (self.rr.grant == i))
                    else:
                        self.comb += dest.eq(source)

        # connect bus requests to round-robin selector
        reqs = [m.cyc for m in masters]
        self.comb += self.rr.request.eq(Cat(*reqs))


class Decoder(LiteXModule):
    # slaves is a list of pairs:
    # 0) function that takes the address signal and returns a FHDL expression
    #    that evaluates to 1 when the slave is selected and 0 otherwise.
    # 1) wishbone.Slave reference.
    # register adds flip-flops after the address comparators. Improves timing,
    # but breaks Wishbone combinatorial feedback.
    def __init__(self, master, slaves, register=False):
        ns = len(slaves)
        slave_sel = Signal(ns)
        slave_sel_r = Signal(ns)

        # decode slave addresses
        self.comb += [slave_sel[i].eq(fun(master.adr))
            for i, (fun, bus) in enumerate(slaves)]
        if register:
            self.sync += slave_sel_r.eq(slave_sel)
        else:
            self.comb += slave_sel_r.eq(slave_sel)

        # connect master->slaves signals except cyc
        for slave in slaves:
            for name, size, direction in _layout:
                if direction == DIR_M_TO_S and name != "cyc":
                    self.comb += getattr(slave[1], name).eq(getattr(master, name))

        # combine cyc with slave selection signals
        self.comb += [slave[1].cyc.eq(master.cyc & slave_sel[i])
            for i, slave in enumerate(slaves)]

        # generate master ack (resp. err) by ORing all slave acks (resp. errs)
        self.comb += [
            master.ack.eq(Reduce("OR", [slave[1].ack for slave in slaves])),
            master.err.eq(Reduce("OR", [slave[1].err for slave in slaves]))
        ]

        # mux (1-hot) slave data return
        masked = [Replicate(slave_sel_r[i], len(master.dat_r)) & slaves[i][1].dat_r for i in range(ns)]
        self.comb += master.dat_r.eq(Reduce("OR", masked))


class InterconnectShared(LiteXModule):
    def __init__(self, masters, slaves, register=False, timeout_cycles=1e6, arbiter="cycle"):
        data_width, addressing = get_check_parameters(ports=masters + [s for _, s in slaves])
        adr_width = max([m.adr_width for m in masters])
        shared = Interface(data_width=data_width, adr_width=adr_width, addressing=addressing)
        self.arbiter = Arbiter(masters, shared, mode=arbiter)
        self.decoder = Decoder(shared, slaves, register)
        if timeout_cycles is not None:
            self.timeout = Timeout(shared, timeout_cycles)


class Crossbar(LiteXModule):
    def __init__(self, masters, slaves, register=False, timeout_cycles=1e6, arbiter="cycle"):
        data_width, addressing = get_check_parameters(ports=masters + [s for _, s in slaves])
        matches, busses = zip(*slaves)
        adr_width = max([m.adr_width for m in masters])
        access = [[Interface(data_width=data_width, adr_width=adr_width, addressing=addressing) for j in slaves] for i in masters]
        # Timeouts: one per slave, after its arbitration (waiting for another master is not a timeout) and
        # one per master for the accesses that are not decoded by any slave.
        if timeout_cycles is not None:
            self.timeout       = LiteXModule()
            self.timeout.error = Signal()
            errors             = []

        def add_timeout(interface):
            timeout = Timeout(interface, timeout_cycles)
            self.timeout.submodules += timeout
            errors.append(timeout.error)
            return interface

        def unmapped(adr):
            return reduce(or_, [match(adr) for match in matches]) == 0

        # decode each master into its access row
        for row, master in zip(access, masters):
            row = list(zip(matches, row))
            if timeout_cycles is not None:
                row.append((unmapped, add_timeout(Interface(data_width=data_width, adr_width=adr_width, addressing=addressing))))
            self.submodules += Decoder(master, row, register)
        # arbitrate each access column onto its slave
        for column, bus in zip(zip(*access), busses):
            if timeout_cycles is not None:
                slave = bus
                bus   = Interface(data_width=data_width, adr_width=adr_width, addressing=addressing)
                self.comb += bus.connect(slave)
                add_timeout(bus)
            self.submodules += Arbiter(column, bus, mode=arbiter)
        if timeout_cycles is not None:
            self.comb += self.timeout.error.eq(reduce(or_, errors))

# Wishbone Data Width Converter --------------------------------------------------------------------

class DownConverter(LiteXModule):
    """DownConverter

    This module splits Wishbone accesses from a master interface to a smaller slave interface.

    Writes:
        Writes from master are splitted N writes to the slave. Access is acked when the last
        access is acked by the slave.

    Reads:
        Read from master are splitted in N reads to the the slave. Read datas from
        the slave are cached before being presented concatenated on the last access.

    """
    def __init__(self, master, slave):
        # Parameters/Checks.
        # FIXME: Test/Remove byte addressing limitation.
        if master.addressing != "word":
            raise ValueError("Master must be word-addressed (byte addressing not supported).")
        if slave.addressing != "word":
            raise ValueError("Slave must be word-addressed (byte addressing not supported).")
        dw_from = len(master.dat_w)
        dw_to   = len(slave.dat_w)
        ratio   = dw_from//dw_to

        # # #

        # Signals.
        skip  = Signal()
        done  = Signal()
        count = Signal(max=ratio)
        # Latch sub-access errors to report them on the final beat (a Wishbone err, with or
        # without ack, previously hung the converter or was silently reported as a clean ack).
        err   = Signal()

        # Control Path.
        self.comb += [
            done.eq(count == (ratio - 1)),

            Case(master.cti, {
                # incrementing address burst cycle
                CTI_BURST_INCREMENTING: slave.cti.eq(CTI_BURST_INCREMENTING),
                # end current burst cycle
                CTI_BURST_END: slave.cti.eq(Mux(done, CTI_BURST_END,
                                                CTI_BURST_INCREMENTING)),
                # unsupported burst cycle
                "default": slave.cti.eq(CTI_BURST_NONE),
            }),
            # wrap conversion not supported
            If(master.bte != 0, slave.cti.eq(CTI_BURST_NONE)),

            If(master.stb & master.cyc,
                skip.eq((slave.sel == 0) & (slave.cti == CTI_BURST_NONE)),
                slave.cyc.eq(~skip),
                slave.stb.eq(~skip),
                slave.we.eq(master.we),
                If(slave.ack | slave.err | skip,
                    If(err | slave.err,
                        master.err.eq(done)
                    ).Else(
                        master.ack.eq(done)
                    )
                )
            )
        ]
        self.sync += [
            If((slave.stb & slave.cyc & (slave.ack | slave.err)) | skip,
                count.eq(count + 1),
                If(slave.err,
                    err.eq(1)
                )
            ),
            If(master.ack | master.err | ~master.cyc,
                count.eq(0),
                err.eq(0)
            )
        ]

        # Address.
        self.comb += slave.adr.eq(Cat(count, master.adr))

        # Write Datapath.
        self.comb += Case(count, {i: slave.dat_w.eq(master.dat_w[i*dw_to:]) for i in range(ratio)})
        self.comb += Case(count, {i: slave.sel.eq(master.sel[i*dw_to//8:])  for i in range(ratio)}),

        # Read Datapath.
        dat_r = Signal(dw_from, reset_less=True)
        self.comb += master.dat_r.eq(Cat(dat_r[dw_to:], slave.dat_r))
        self.sync += If(slave.ack | skip, dat_r.eq(master.dat_r))

class UpConverter(LiteXModule):
    """UpConverter"""
    def __init__(self, master, slave):
        # Parameters/Checks.
        # FIXME: Test/Remove byte addressing limitation.
        if master.addressing != "word":
            raise ValueError("Master must be word-addressed (byte addressing not supported).")
        if slave.addressing != "word":
            raise ValueError("Slave must be word-addressed (byte addressing not supported).")
        dw_from = len(master.dat_w)
        dw_to   = len(slave.dat_w)
        ratio   = dw_to//dw_from

        # # #

        # A narrow master burst can span multiple lanes of a single wider slave word.
        # Forwarding CTI/BTE as a native wide burst would make bursting slaves advance
        # the address too early, so collapse the widened side to classic cycles.
        self.comb += master.connect(slave, omit={"adr", "sel", "dat_w", "dat_r", "cti", "bte"})
        self.comb += [
            slave.cti.eq(CTI_BURST_NONE),
            slave.bte.eq(0),
        ]
        cases = {}
        for i in range(ratio):
            cases[i] = [
                slave.adr.eq(master.adr[int(log2(ratio)):]),
                slave.sel[i*dw_from//8:(i+1)*dw_from//8].eq(master.sel),
                slave.dat_w[i*dw_from:(i+1)*dw_from].eq(master.dat_w),
                master.dat_r.eq(slave.dat_r[i*dw_from:(i+1)*dw_from]),
        ]
        self.comb += Case(master.adr[:int(log2(ratio))], cases)

class Converter(LiteXModule):
    """Converter

    This module is a wrapper for DownConverter and UpConverter.
    It should preferably be used rather than direct instantiations
    of specific converters.
    """
    def __init__(self, master, slave):
        self.master = master
        self.slave = slave
        # FIXME: Test/Remove byte addressing limitation.
        if master.addressing != "word":
            raise ValueError("Master must be word-addressed (byte addressing not supported).")
        if slave.addressing != "word":
            raise ValueError("Slave must be word-addressed (byte addressing not supported).")

        # # #

        # Signals.
        dw_from = len(master.dat_r)
        dw_to   = len(slave.dat_r)

        # DownConverter.
        if dw_from > dw_to:
            downconverter = DownConverter(master, slave)
            self.submodules += downconverter
        # UpConverter.
        elif dw_from < dw_to:
            upconverter = UpConverter(master, slave)
            self.submodules += upconverter
        # Direct Connect.
        else:
            self.comb += master.connect(slave)

# Wishbone SRAM ------------------------------------------------------------------------------------

class SRAM(LiteXModule):
    autocsr_exclude = {"mem"}
    def __init__(self, mem_or_size, read_only=None, write_only=None, init=None, bus=None, name=None):
        # Resolve read_only first (it can be promoted from the Memory's bus_read_only attribute)
        # so that the bus mode reflects the actual generated RTL.
        if read_only is None:
            if isinstance(mem_or_size, Memory) and hasattr(mem_or_size, "bus_read_only"):
                read_only = mem_or_size.bus_read_only
            else:
                read_only = False
        if read_only:
            mode = "r"
        elif write_only:
            mode = "w"
        else:
            mode = "rw"
        if bus is None:
            bus = Interface(data_width=32, address_width=32, addressing="word", mode=mode)
        else:
            bus.mode = mode
            # FIXME: Test/Remove byte addressing limitation.
            if bus.addressing != "word":
                raise ValueError("Wishbone SRAM bus must be word-addressed (byte addressing not supported).")
        self.bus = bus
        bus_data_width = len(self.bus.dat_r)
        if isinstance(mem_or_size, Memory):
            assert(mem_or_size.width <= bus_data_width)
            self.mem = mem_or_size
        else:
            self.mem = Memory(bus_data_width, mem_or_size//(bus_data_width//8), init=init, name=name)
        if not read_only and (self.mem.width % 8):
            raise ValueError("Writable Wishbone SRAM memory width must be a multiple of 8 bits.")

        # # #

        adr_burst = Signal()

        # Burst support.
        # --------------

        if self.bus.bursting:
            adr_wrap_mask = Array((0b0000, 0b0011, 0b0111, 0b1111))
            adr_wrap_max  = adr_wrap_mask[-1].bit_length()

            adr_burst_wrap = Signal()
            adr_latched    = Signal()

            adr_counter        = Signal(len(self.bus.adr))
            adr_counter_base   = Signal(len(self.bus.adr))
            adr_counter_offset = Signal(adr_wrap_max)
            adr_offset_lsb     = Signal(adr_wrap_max)
            adr_offset_msb     = Signal(len(self.bus.adr))

            adr_next = Signal(len(self.bus.adr))

            # Only Incrementing Burts are supported.
            self.comb += [
                Case(self.bus.cti, {
                    # incrementing address burst cycle
                    CTI_BURST_INCREMENTING: adr_burst.eq(1),
                    # end current burst cycle
                    CTI_BURST_END: adr_burst.eq(0),
                    # unsupported burst cycle
                    "default": adr_burst.eq(0)
                }),
                adr_burst_wrap.eq(self.bus.bte[0] | self.bus.bte[1]),
                adr_counter_base.eq(
                    Cat(self.bus.adr[:adr_wrap_max] & ~adr_wrap_mask[self.bus.bte],
                       self.bus.adr[adr_wrap_max:]
                    )
                )
            ]

            # Latch initial address (without wrapping bits and wrap offset).
            self.sync += [
                If(self.bus.cyc & self.bus.stb & adr_burst,
                    adr_latched.eq(1),
                    # Latch initial address, then increment it every clock cycle
                    If(adr_latched,
                        adr_counter.eq(adr_counter + 1)
                    ).Else(
                        adr_counter_offset.eq(self.bus.adr & adr_wrap_mask[self.bus.bte]),
                        adr_counter.eq(adr_counter_base +
                            Cat(~self.bus.we, Replicate(0, len(adr_counter)-1))
                        )
                    ),
                    If(self.bus.cti == CTI_BURST_END,
                        adr_latched.eq(0),
                        adr_counter.eq(0),
                        adr_counter_offset.eq(0)
                    )
                ).Else(
                    adr_latched.eq(0),
                    adr_counter.eq(0),
                    adr_counter_offset.eq(0)
                ),
            ]

            # Next Address = counter value without wrapped bits + wrapped counter bits with offset.
            self.comb += [
                adr_offset_lsb.eq((adr_counter + adr_counter_offset) & adr_wrap_mask[self.bus.bte]),
                adr_offset_msb.eq(Cat(adr_counter[:adr_wrap_max] & ~adr_wrap_mask[self.bus.bte], adr_counter[adr_wrap_max:])),
                adr_next.eq(adr_offset_msb + adr_offset_lsb)
            ]

        # # #

        # Memory.
        # -------
        port = self.mem.get_port(
            write_capable  = not read_only,
            we_granularity = 8,
            mode           = READ_FIRST if read_only else WRITE_FIRST,
        )
        self.specials += self.mem, port
        # Generate write enable signal
        if not read_only:
            self.comb += [port.we[i].eq(self.bus.cyc & self.bus.stb & self.bus.we & self.bus.sel[i])
                for i in range(self.mem.width//8)]
        # Address and data
        self.comb += port.adr.eq(self.bus.adr[:len(port.adr)])
        if self.bus.bursting:
            self.comb += If(adr_burst & adr_latched,
                port.adr.eq(adr_next[:len(port.adr)]),
            )

        if not write_only:
            self.comb += self.bus.dat_r.eq(port.dat_r)

        if not read_only:
            self.comb += port.dat_w.eq(self.bus.dat_w)

        # Generate Ack.
        self.sync += [
            self.bus.ack.eq(0),
            If(self.bus.cyc & self.bus.stb & (~self.bus.ack | adr_burst), self.bus.ack.eq(1))
        ]

# Wishbone To CSR ----------------------------------------------------------------------------------

class Wishbone2CSR(LiteXModule):
    def __init__(self, bus_wishbone=None, bus_csr=None, register=True):
        self.csr = bus_csr
        if self.csr is None:
            # If no CSR bus provided, create it with default parameters.
            self.csr = csr_bus.Interface()
        self.wishbone = bus_wishbone
        if self.wishbone is None:
            # If no Wishbone bus provided, create it with default parameters.
            self.wishbone = Interface()

        wishbone_data_width = self.wishbone.data_width
        csr_data_width      = self.csr.data_width
        if wishbone_data_width < csr_data_width:
            raise ValueError("Wishbone data width must be >= CSR data width.")
        if (wishbone_data_width % csr_data_width) != 0:
            raise ValueError("Wishbone data width must be a multiple of CSR data width.")
        if (self.csr.alignment % csr_data_width) != 0:
            raise ValueError("CSR alignment must be a multiple of CSR data width.")

        # # #

        # A Wishbone access wider than the CSR alignment can select several CSRs: split it into one
        # access per CSR alignment unit.
        bus = self.wishbone
        if wishbone_data_width > self.csr.alignment:
            if bus.addressing == "byte":
                adr_shift = log2_int(wishbone_data_width//8)
                bus = Interface(data_width=wishbone_data_width, adr_width=len(self.wishbone.adr) - adr_shift, addressing="word")
                self.comb += self.wishbone.connect(bus, omit={"adr"})
                self.comb += bus.adr.eq(self.wishbone.adr[adr_shift:])
            wide_bus = bus
            bus      = Interface(
                data_width = self.csr.alignment,
                adr_width  = len(wide_bus.adr) + log2_int(wishbone_data_width//self.csr.alignment),
                addressing = "word")
            self.converter      = Converter(wide_bus, bus)
            wishbone_data_width = self.csr.alignment

        ratio               = wishbone_data_width//csr_data_width
        csr_bytes           = csr_data_width//8
        wishbone_bytes      = wishbone_data_width//8
        csr_alignment_bytes = self.csr.alignment//8

        selected = Signal(max=max(2, ratio))
        self.comb += selected.eq(0)
        for i in reversed(range(ratio)):
            self.comb += If(bus.sel[i*csr_bytes:(i + 1)*csr_bytes] != 0,
                selected.eq(i)
            )

        def get_csr_adr():
            # Convert Wishbone addresses to CSR alignment units. CSR addresses are expressed in
            # CONFIG_CSR_ALIGNMENT-sized slots, independently of the CSR subregister data width.
            if bus.addressing == "byte":
                return bus.adr[log2_int(csr_alignment_bytes):]
            return bus.adr[log2_int(csr_alignment_bytes//wishbone_bytes):]

        csr_adr = get_csr_adr()
        dat_ws  = Array(
            bus.dat_w[i*csr_data_width:(i + 1)*csr_data_width]
            for i in range(ratio)
        )
        selected_r = Signal(max=max(2, ratio))

        # Registered Access.
        if register:
            self.fsm = fsm = FSM(reset_state="IDLE")
            fsm.act("IDLE",
                NextValue(self.csr.dat_w, dat_ws[selected]),
                If(bus.cyc & bus.stb,
                    NextValue(selected_r, selected),
                    NextValue(self.csr.adr, csr_adr),
                    NextValue(self.csr.re, ~bus.we & (bus.sel != 0)),
                    NextValue(self.csr.we,  bus.we & (bus.sel != 0)),
                    NextState("WRITE-READ")
                )
            )
            fsm.act("WRITE-READ",
                NextValue(self.csr.adr, 0),
                NextValue(self.csr.re, 0),
                NextValue(self.csr.we, 0),
                NextState("ACK")
            )
            fsm.act("ACK",
                bus.ack.eq(1),
                bus.dat_r.eq(0),
                Case(selected_r, {
                    i: bus.dat_r[
                        i*csr_data_width:(i + 1)*csr_data_width
                    ].eq(self.csr.dat_r)
                    for i in range(ratio)
                }),
                NextState("IDLE")
            )
        # Un-Registered Access.
        else:
            self.fsm = fsm = FSM(reset_state="WRITE-READ")
            fsm.act("WRITE-READ",
                self.csr.dat_w.eq(dat_ws[selected]),
                If(bus.cyc & bus.stb,
                    self.csr.adr.eq(csr_adr),
                    self.csr.re.eq(~bus.we & (bus.sel != 0)),
                    self.csr.we.eq( bus.we & (bus.sel != 0)),
                    NextState("ACK")
                )
            )
            fsm.act("ACK",
                bus.ack.eq(1),
                bus.dat_r.eq(0),
                Case(selected, {
                    i: bus.dat_r[
                        i*csr_data_width:(i + 1)*csr_data_width
                    ].eq(self.csr.dat_r)
                    for i in range(ratio)
                }),
                NextState("WRITE-READ")
            )

# Wishbone Cache -----------------------------------------------------------------------------------

class Cache(LiteXModule):
    """Cache

    This module is a write-back wishbone cache that can be used as a L2 cache. Cachesize (in 32-bit
    words) is the size of the data store and must be a power of 2.
    With with_bursting, read bursts can acknowledge consecutive lanes of a wider slave word on
    consecutive cycles. Equal/narrower slave widths retain the normal hit path.
    With with_refill_bypass, read misses can acknowledge directly from an equal/wider slave's
    refill response; this adds a combinational path from slave data/ack to the master.
    """
    def __init__(self, cachesize, master, slave, reverse=True,
        with_bursting=False, with_refill_bypass=False):
        self.master = master
        self.slave  = slave

        # # #

        # Parameters.
        # -----------
        dw_from = len(master.dat_r)
        dw_to   = len(slave.dat_r)
        if dw_to > dw_from and (dw_to % dw_from) != 0:
            raise ValueError("Slave data width must be a multiple of {dw}".format(dw=dw_from))
        if dw_to < dw_from and (dw_from % dw_to) != 0:
            raise ValueError("Master data width must be a multiple of {dw}".format(dw=dw_to))
        # The address split below assumes word addressing on both sides.
        if master.addressing != "word":
            raise ValueError("Cache master must be word-addressed (byte addressing not supported).")
        if slave.addressing != "word":
            raise ValueError("Cache slave must be word-addressed (byte addressing not supported).")

        # Bypass.
        # -------
        if cachesize == 0:
            if dw_to != dw_from:
                raise ValueError("Cache bypass (cachesize=0) requires equal Master/Slave data widths "
                                 "({} vs {}), use a Converter.".format(dw_from, dw_to))
            self.comb += master.connect(slave)
            return

        # Address Split.
        # --------------
        # TAG | LINE NUMBER | LINE OFFSET.
        offsetbits                    = log2_int(max(dw_to//dw_from, 1))
        addressbits                   = len(slave.adr) + offsetbits
        linebits                      = log2_int(cachesize*32) - log2_int(max(dw_from, dw_to))
        tagbits                       = addressbits - linebits
        wordbits                      = log2_int(max(dw_from//dw_to, 1))
        adr_offset, adr_line, adr_tag = split(master.adr, offsetbits, linebits, tagbits)
        word                          = Signal(wordbits) if wordbits else None

        # A wide data-memory word already contains several CPU words. During a
        # read burst, select the live lane without another synchronous RAM read.
        # Check the registered RAM index as well as the tag: an address change
        # must never acknowledge data left over from the previous cache line.
        bursting = with_bursting and offsetbits != 0
        read_burst = (master.cti == CTI_BURST_INCREMENTING) | (master.cti == CTI_BURST_CONSTANT)
        if bursting:
            adr_line_r = Signal.like(adr_line)
            self.sync += adr_line_r.eq(adr_line)

        # Data Memory.
        # ------------
        data_mem  = Memory(dw_to*2**wordbits, 2**linebits)
        data_port = data_mem.get_port(write_capable=True, we_granularity=8)
        self.specials += data_mem, data_port

        write_from_slave = Signal()
        if adr_offset is None:
            adr_offset_r = None
        else:
            adr_offset_r = Signal(offsetbits, reset_less=True)
            self.sync += adr_offset_r.eq(adr_offset)

        read_offset = adr_offset_r
        if bursting:
            # Share the cache-data lane mux between normal and burst hits.
            # Switching a small lane index costs less than duplicating the
            # wide-word mux and then selecting between two complete CPU words.
            read_offset = Signal(offsetbits)
            self.comb += read_offset.eq(adr_offset_r)

        read_data = data_port.dat_r
        if with_refill_bypass and dw_to >= dw_from:
            # Both sources use the same lane selection. Selecting the source
            # before the lane mux avoids two independent wide-word selectors.
            read_from_refill = Signal()
            read_data = Signal.like(data_port.dat_r)
            self.comb += read_data.eq(Mux(read_from_refill, slave.dat_r, data_port.dat_r))

        self.comb += [
            data_port.adr.eq(adr_line),
            If(write_from_slave,
                displacer(slave.dat_r, word, data_port.dat_w),
                displacer(Replicate(1, dw_to//8), word, data_port.we)
            ).Else(
                data_port.dat_w.eq(Replicate(master.dat_w, max(dw_to//dw_from, 1))),
                If(master.cyc & master.stb & master.we & master.ack,
                    displacer(master.sel, adr_offset, data_port.we, 2**offsetbits, reverse=reverse)
                )
            ),
            chooser(data_port.dat_r, word, slave.dat_w),
            slave.sel.eq(2**(dw_to//8)-1),
            chooser(read_data, read_offset, master.dat_r, reverse=reverse)
        ]


        # Tag memory.
        # -----------
        # A line is only valid once refilled: without it, the lines would hit on tag 0 after power-up.
        tag_layout = [("tag", tagbits), ("dirty", 1), ("valid", 1)]
        tag_mem    = Memory(layout_len(tag_layout), 2**linebits)
        tag_port   = tag_mem.get_port(write_capable=True)
        self.specials += tag_mem, tag_port
        tag_do = Record(tag_layout)
        tag_di = Record(tag_layout)
        self.comb += [
            tag_do.raw_bits().eq(tag_port.dat_r),
            tag_port.dat_w.eq(tag_di.raw_bits())
        ]

        self.comb += [
            tag_port.adr.eq(adr_line),
            tag_di.tag.eq(adr_tag),
            tag_di.valid.eq(1),
        ]
        if word is not None:
            self.comb += slave.adr.eq(Cat(word, adr_line, tag_do.tag))
        else:
            self.comb += slave.adr.eq(Cat(adr_line, tag_do.tag))

        # Slave word compute.
        # -------------------
        # word_clr and word_inc will be simplified at synthesis when wordbits=0.
        word_clr = Signal()
        word_inc = Signal()
        if word is not None:
            self.sync += [
                If(word_clr,
                    word.eq(0),
                ).Elif(word_inc,
                    word.eq(word+1)
                )
            ]

        def word_is_last(word):
            if word is not None:
                return word == 2**wordbits-1
            else:
                return 1

        # FSM.
        # ----
        self.fsm = fsm = FSM(reset_state="IDLE")
        hit_next = [NextState("IDLE")]
        if bursting:
            hit_next = [If(~master.we & read_burst,
                NextState("BURST")
            ).Else(
                NextState("IDLE")
            )]
        refill_next = [NextState("TEST_HIT")]
        if with_refill_bypass and dw_to >= dw_from:
            # The whole cache line arrives in this beat. Return the requested
            # lane while filling RAM, avoiding the subsequent TEST_HIT cycle.
            # Writes still need TEST_HIT to apply byte enables and mark dirty.
            refill_next = [If(master.cyc & master.stb & ~master.we,
                master.ack.eq(1),
                read_from_refill.eq(1),
                *hit_next,
            ).Else(
                NextState("TEST_HIT")
            )]
        fsm.act("IDLE",
            If(master.cyc & master.stb,
                NextState("TEST_HIT")
            )
        )
        fsm.act("TEST_HIT",
            word_clr.eq(1),
            If(tag_do.valid & (tag_do.tag == adr_tag),
                master.ack.eq(1),
                If(master.we,
                    tag_di.dirty.eq(1),
                    tag_port.we.eq(1)
                ),
                *hit_next,
            ).Else(
                If(tag_do.dirty,
                    NextState("EVICT")
                ).Else(
                    # Write the tag first to set the slave address
                    tag_port.we.eq(1),
                    word_clr.eq(1),
                    NextState("REFILL")
                )
            )
        )

        if bursting:
            fsm.act("BURST",
                # Read data is only consumed with ACK, so lane selection need
                # not depend on the tag/address/enable checks below.
                read_offset.eq(adr_offset),
                If(~master.cyc | ~master.stb,
                    NextState("IDLE")
                ).Elif(master.we | (adr_line != adr_line_r) | (tag_do.tag != adr_tag),
                    # Let both synchronous memories catch up before testing the
                    # next line, or using the normal byte-write/dirty-tag path.
                    NextState("TEST_HIT")
                ).Else(
                    master.ack.eq(1),
                    If(~read_burst, NextState("IDLE"))
                )
            )

        fsm.act("EVICT",
            slave.stb.eq(1),
            slave.cyc.eq(1),
            slave.we.eq(1),
            If(slave.ack,
                word_inc.eq(1),
                 If(word_is_last(word),
                    # Write the tag first to set the slave address
                    tag_port.we.eq(1),
                    word_clr.eq(1),
                    NextState("REFILL")
                )
            )
        )
        fsm.act("REFILL",
            slave.stb.eq(1),
            slave.cyc.eq(1),
            slave.we.eq(0),
            If(slave.ack,
                write_from_slave.eq(1),
                word_inc.eq(1),
                If(word_is_last(word),
                    *refill_next,
                ).Else(
                    NextState("REFILL")
                )
            )
        )
