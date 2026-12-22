#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import pytest

from migen import *

from litex.soc.interconnect import wishbone
from litex.soc.interconnect.axi import *

CYCLES = 32

# Slave 0 always responds, slave 1 never does and nothing is mapped at 0x2000. Accesses to slave 0 have
# to be served while another master waits for its timeout.

def decoder(n, shift):
    return lambda a: a[shift:] == n

@passive
def count_errors(dut, errors):
    while True:
        errors.append((yield dut.timeout.error))
        assert len(errors) < 1000, "access stalled"
        yield

@pytest.mark.parametrize("register", [False, True])
@pytest.mark.parametrize("address", [0x1000, 0x2000])
def test_wishbone_crossbar_timeout(address, register):
    masters = [wishbone.Interface(data_width=32, address_width=32, addressing="byte") for _ in range(2)]
    slaves  = [wishbone.Interface(data_width=32, address_width=32, addressing="byte") for _ in range(2)]
    dut     = wishbone.Crossbar(masters, [(decoder(n, 12), slave) for n, slave in enumerate(slaves)],
        register=register, timeout_cycles=CYCLES)
    dut.comb += slaves[0].ack.eq(slaves[0].cyc & slaves[0].stb), slaves[0].dat_r.eq(0x5a5a5a5a)
    errors, order = [], []

    def generator(n, address, expected, count):
        for _ in range(count):
            assert (yield from masters[n].read(address)) == expected
            order.append(n)

    run_simulation(dut, [
        generator(0, address, 0xffffffff, 2),
        generator(1, 0x0000,  0x5a5a5a5a, 8),
        count_errors(dut, errors)])
    assert sum(errors) == 2
    assert order[:8] == [1]*8


@pytest.mark.parametrize("address", [0x1000, 0x2000])
@pytest.mark.parametrize("interface_cls, crossbar_cls", [
    (AXILiteInterface, AXILiteCrossbar),
    (AXIInterface,     AXICrossbar),
])
def test_axi_crossbar_timeout(interface_cls, crossbar_cls, address):
    masters = [interface_cls(data_width=32, address_width=32) for _ in range(2)]
    slaves  = [interface_cls(data_width=32, address_width=32) for _ in range(2)]
    dut     = crossbar_cls(masters, [(decoder(n, 10), slave)
        for n, slave in enumerate(slaves)], timeout_cycles=CYCLES)
    errors, order = [], []

    @passive
    def slave_generator(slave):
        while True:
            yield slave.ar.ready.eq(1)
            yield
            while not (yield slave.ar.valid):
                yield
            yield slave.ar.ready.eq(0)
            yield slave.r.data.eq(0x5a5a5a5a)
            yield slave.r.last.eq(1)
            yield slave.r.valid.eq(1)
            yield
            while not (yield slave.r.ready):
                yield
            yield slave.r.valid.eq(0)

    def read(n, address, expected, count):
        master = masters[n]
        for _ in range(count):
            yield master.ar.addr.eq(address)
            yield master.ar.valid.eq(1)
            yield master.r.ready.eq(1)
            yield
            cycles = 0
            while not (yield master.ar.ready):
                yield
                cycles += 1
                assert cycles < 10*CYCLES
            yield master.ar.valid.eq(0)
            while not (yield master.r.valid):
                yield
                cycles += 1
                assert cycles < 10*CYCLES
            assert ((yield master.r.resp), (yield master.r.data)) == expected
            order.append(n)
            yield

    def write(n, address):
        master = masters[n]
        yield master.b.ready.eq(1)
        yield master.aw.addr.eq(address)
        yield master.aw.valid.eq(1)
        yield master.w.last.eq(1)
        yield master.w.valid.eq(1)
        aw_done, w_done = False, False
        for _ in range(10*CYCLES):
            yield
            if not aw_done and (yield master.aw.ready):
                aw_done = True
                yield master.aw.valid.eq(0)
            if not w_done and (yield master.w.ready):
                w_done = True
                yield master.w.valid.eq(0)
            if (yield master.b.valid):
                assert (yield master.b.resp) == RESP_SLVERR
                return
        assert False, "write stalled"

    def master_0():
        yield from read(0, address, (RESP_SLVERR, 0xffffffff), 2)
        yield from write(0, address)

    run_simulation(dut, [
        master_0(),
        read(1, 0x0000, (RESP_OKAY, 0x5a5a5a5a), 8),
        slave_generator(slaves[0]),
        count_errors(dut, errors)])
    assert sum(errors) == 3
    assert order[:8] == [1]*8
