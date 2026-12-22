#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import random

import pytest

from migen import *

from litex.soc.interconnect.axi import *

# Masters can present the next commands before the datas/responses of the previous ones, and write datas
# before their command: the lanes have to follow the datas, not the current addresses.

@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("dw_from, dw_to", [(32, 64), (8, 32), (32, 256)])
def test_up_converter_pipelined(dw_from, dw_to, seed):
    prng   = random.Random(seed)
    master = AXILiteInterface(data_width=dw_from, address_width=32)
    slave  = AXILiteInterface(data_width=dw_to,   address_width=32)
    dut    = AXILiteConverter(master, slave)
    count  = 60
    size   = 256
    mem    = [prng.randrange(256) for _ in range(size)] # Slave memory (bytes).
    init   = list(mem)
    step   = dw_from//8
    # Reads in the first half (constant), writes in the second half.
    reads  = [prng.randrange(size//2//step)*step for _ in range(count)]
    writes = [(size//2 + prng.randrange(size//2//step)*step, prng.randrange(2**dw_from), prng.randrange(2**step))
        for _ in range(count)]
    datas  = []

    # Half of the runs without idle cycles.
    def delay(n=4):
        if seed % 2:
            for _ in range(prng.randrange(n)):
                yield

    def send(channel, beats):
        for beat in beats:
            for name, value in beat.items():
                yield getattr(channel, name).eq(value)
            yield channel.valid.eq(1)
            yield
            while not (yield channel.ready):
                yield
            yield channel.valid.eq(0)
            yield from delay()

    def r_generator():
        cycles = 0
        while len(datas) != count:
            yield master.r.ready.eq((seed % 2 == 0) or prng.randrange(2))
            yield
            if (yield master.r.valid) and (yield master.r.ready):
                datas.append((yield master.r.data))
            cycles += 1
            assert cycles < 5000, "read stalled"

    def b_generator():
        yield master.b.ready.eq(1)
        responses, cycles = 0, 0
        while responses != count:
            yield
            responses += (yield master.b.valid)
            cycles += 1
            assert cycles < 5000, "write stalled"

    prng_slave = random.Random(1000 + seed)

    @passive
    def slave_read():
        pending = []
        while True:
            yield slave.ar.ready.eq(prng_slave.randrange(2))
            if pending and not (yield slave.r.valid) and prng_slave.randrange(2):
                base = pending[0]
                yield slave.r.data.eq(int.from_bytes(bytes(mem[base:base + dw_to//8]), "little"))
                yield slave.r.valid.eq(1)
            yield
            if (yield slave.ar.valid) and (yield slave.ar.ready):
                pending.append((yield slave.ar.addr))
            if (yield slave.r.valid) and (yield slave.r.ready):
                pending.pop(0)
                yield slave.r.valid.eq(0)

    @passive
    def slave_write():
        aws, ws, bs = [], [], 0
        while True:
            yield slave.aw.ready.eq(prng_slave.randrange(2))
            yield slave.w.ready.eq(prng_slave.randrange(2))
            if bs and not (yield slave.b.valid):
                yield slave.b.valid.eq(1)
            yield
            if (yield slave.b.valid) and (yield slave.b.ready):
                bs -= 1
                yield slave.b.valid.eq(0)
            if (yield slave.aw.valid) and (yield slave.aw.ready):
                aws.append((yield slave.aw.addr))
            if (yield slave.w.valid) and (yield slave.w.ready):
                ws.append(((yield slave.w.data), (yield slave.w.strb)))
            while aws and ws:
                base, (data, strb) = aws.pop(0), ws.pop(0)
                for i in range(dw_to//8):
                    if strb & (1 << i):
                        mem[base + i] = (data >> 8*i) & 0xff
                bs += 1

    run_simulation(dut, [
        send(master.ar, [{"addr": addr} for addr in reads]),
        send(master.aw, [{"addr": addr} for addr, _, _ in writes]),
        send(master.w,  [{"data": data, "strb": strb} for _, data, strb in writes]),
        r_generator(), b_generator(), slave_read(), slave_write(),
    ])
    assert datas == [int.from_bytes(bytes(init[addr:addr + step]), "little") for addr in reads]
    reference = list(init)
    for addr, data, strb in writes:
        for i in range(step):
            if strb & (1 << i):
                reference[addr + i] = (data >> 8*i) & 0xff
    assert mem == reference


@pytest.mark.parametrize("dw_to", [32, 64])
def test_up_converter_response_with_command(dw_to):
    # Slave responding in the cycle it accepts the command (ex: low-latency AXILite2Wishbone).
    master = AXILiteInterface(data_width=16, address_width=32)
    slave  = AXILiteInterface(data_width=dw_to, address_width=32)
    dut    = AXILiteConverter(master, slave)
    lanes  = dw_to//16
    dut.comb += [
        slave.ar.ready.eq(slave.r.ready),
        slave.r.valid.eq(slave.ar.valid),
        slave.r.data.eq(sum((0x1000 + i) << 16*i for i in range(lanes))),
    ]

    def generator():
        yield master.r.ready.eq(1)
        yield master.ar.valid.eq(1)
        for i in range(3*lanes):
            yield master.ar.addr.eq(2*i)
            yield
            assert (yield master.r.valid) == 1
            assert (yield master.r.data)  == 0x1000 + (i % lanes)

    run_simulation(dut, generator())
