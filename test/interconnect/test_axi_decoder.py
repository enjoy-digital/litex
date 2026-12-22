#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import random

import pytest

from migen import *

from litex.soc.interconnect.axi import *

# Decoder Write Routing ----------------------------------------------------------------------------

# Masters are allowed to present/transfer write datas before, with or after their command, and to queue
# the next ones while the previous responses are pending: each data has to reach the slave of its command.

@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("w_first", [False, True])
@pytest.mark.parametrize("interface_cls, decoder_cls", [
    (AXILiteInterface, AXILiteDecoder),
    (AXIInterface,     AXIDecoder),
])
def test_decoder_write_datas_routing(interface_cls, decoder_cls, w_first, seed):
    prng     = random.Random(seed)
    is_full  = interface_cls is AXIInterface
    n_slaves = 3
    n_writes = 40
    master   = interface_cls(data_width=32, address_width=32)
    slaves   = [interface_cls(data_width=32, address_width=32) for _ in range(n_slaves)]
    dut      = decoder_cls(master, [
        ((lambda i: lambda a: a[10:12] == i)(i), slave) for i, slave in enumerate(slaves)])

    # Writes: (slave, datas).
    writes = []
    for n in range(n_writes):
        length = prng.randrange(1, 5) if is_full else 1
        writes.append((prng.randrange(n_slaves), [(n << 8) | i for i in range(length)]))
    expected  = [[d for s, datas in writes if s == i for d in datas] for i in range(n_slaves)]
    received  = [[] for _ in range(n_slaves)]
    commands  = [[] for _ in range(n_slaves)]
    responses = []

    # Half of the runs without idle cycles.
    def delay():
        if seed % 2:
            for _ in range(prng.randrange(4)):
                yield

    def aw_generator():
        for n, (slave, datas) in enumerate(writes):
            if w_first:
                for _ in range(prng.randrange(6)):
                    yield
            yield master.aw.addr.eq((slave << 12) | (4*n))
            if is_full:
                yield master.aw.len.eq(len(datas) - 1)
            yield master.aw.valid.eq(1)
            yield
            while not (yield master.aw.ready):
                yield
            yield master.aw.valid.eq(0)
            yield from delay()

    def w_generator():
        if not w_first:
            for _ in range(prng.randrange(6)):
                yield
        for _, datas in writes:
            for i, data in enumerate(datas):
                yield master.w.data.eq(data)
                yield master.w.last.eq(i == len(datas) - 1)
                yield master.w.valid.eq(1)
                yield
                while not (yield master.w.ready):
                    yield
                yield master.w.valid.eq(0)
                yield from delay()

    def b_generator():
        yield master.b.ready.eq(1)
        cycles = 0
        while len(responses) != n_writes:
            yield
            if (yield master.b.valid):
                responses.append((yield master.b.resp))
            cycles += 1
            assert cycles < 1500, "write stalled"

    # Slaves with independent AW/W channels (ex: FIFOs, Clock Domain Crossings).
    @passive
    def slave_generator(i, slave, ready):
        aw_count, w_count, b_count = 0, 0, 0
        prng = random.Random(100*seed + i)
        while True:
            yield slave.aw.ready.eq(ready or prng.randrange(2))
            yield slave.w.ready.eq(ready or prng.randrange(2))
            if (b_count < min(aw_count, w_count)) and prng.randrange(4) == 0:
                yield slave.b.valid.eq(1)
            yield
            if (yield slave.aw.valid) and (yield slave.aw.ready):
                commands[i].append((yield slave.aw.addr))
                aw_count += 1
            if (yield slave.w.valid) and (yield slave.w.ready):
                received[i].append((yield slave.w.data))
                w_count += (yield slave.w.last) if is_full else 1
            if (yield slave.b.valid) and (yield slave.b.ready):
                b_count += 1
                yield slave.b.valid.eq(0)

    run_simulation(dut, [
        aw_generator(), w_generator(), b_generator(),
        *[slave_generator(i, slave, ready=(seed % 4) < 2) for i, slave in enumerate(slaves)]
    ])
    assert received == expected
    assert commands == [[(s << 12) | 4*n for n, (s, _) in enumerate(writes) if s == i] for i in range(n_slaves)]
