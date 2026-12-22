#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import pytest

from migen import *

from litex.soc.interconnect.axi import *

CYCLES = 32

def get_dut(full):
    interface_cls, interconnect_cls = {
        False : (AXILiteInterface, AXILiteInterconnectShared),
        True  : (AXIInterface,     AXIInterconnectShared),
    }[full]
    kwargs = {"id_width": 4} if full else {}
    master = interface_cls(data_width=32, address_width=32, **kwargs)
    slaves = [interface_cls(data_width=32, address_width=32, **kwargs) for _ in range(2)]
    dut    = interconnect_cls([master], [
        (lambda a: a[10:] == 0, slaves[0]),
        (lambda a: a[10:] == 1, slaves[1]),
    ], timeout_cycles=CYCLES)
    return dut, master, slaves


def send(channel, beats):
    for beat in beats:
        for name, value in beat.items():
            yield getattr(channel, name).eq(value)
        yield channel.valid.eq(1)
        yield
        while not (yield channel.ready):
            yield
        yield channel.valid.eq(0)


def receive(channel, fields, beats, count, max_cycles=1000):
    yield channel.ready.eq(1)
    for _ in range(max_cycles):
        yield
        if (yield channel.valid):
            beat = []
            for field in fields:
                beat.append((yield getattr(channel, field)))
            beats.append(tuple(beat))
        if len(beats) == count:
            break
    # Check that there is no extra response.
    for _ in range(2*CYCLES):
        yield
        assert not (yield channel.valid)


@passive
def count_errors(dut, errors):
    while True:
        if (yield dut.timeout.error):
            errors.append(1)
        yield

# Reads --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("returned", [0, 1, 3, 7])
@pytest.mark.parametrize("accepted", [0, 1, 2])
def test_axi_read_timeout(accepted, returned):
    # Slave accepting some of the commands, returning some beats of the first one and then stuck.
    dut, master, (slave, _) = get_dut(full=True)
    reads  = [(5, 7), (2, 0), (9, 3)] # ID, Length.
    beats  = []
    errors = []
    if accepted == 0:
        returned = 0

    @passive
    def slave_generator():
        for _ in range(accepted):
            yield slave.ar.ready.eq(1)
            yield
            while not (yield slave.ar.valid):
                yield
        yield slave.ar.ready.eq(0)
        yield slave.r.id.eq(reads[0][0])
        for i in range(returned):
            yield slave.r.data.eq(i)
            yield slave.r.valid.eq(1)
            yield
            while not (yield slave.r.ready):
                yield
        yield slave.r.valid.eq(0)
        while True:
            yield

    run_simulation(dut, [
        send(master.ar, [{"addr": 0x40*n, "id": id, "len": length} for n, (id, length) in enumerate(reads)]),
        receive(master.r, ["id", "last", "resp", "data"], beats, count=sum(length + 1 for _, length in reads)),
        slave_generator(),
        count_errors(dut, errors),
    ])
    expected = [(id, int(i == length), RESP_SLVERR, 0xffffffff) for id, length in reads for i in range(length + 1)]
    expected[:returned] = [(reads[0][0], 0, RESP_OKAY, i) for i in range(returned)]
    assert beats  == expected
    assert len(errors) in range(1, 4) # Up to one per command.


@pytest.mark.parametrize("accepted", [False, True])
def test_axi_lite_read_timeout(accepted):
    dut, master, (slave, _) = get_dut(full=False)
    beats, errors = [], []
    dut.comb += slave.ar.ready.eq(accepted)
    run_simulation(dut, [
        send(master.ar, [{"addr": 4*n} for n in range(3)]),
        receive(master.r, ["resp", "data"], beats, count=3),
        count_errors(dut, errors),
    ])
    assert beats  == [(RESP_SLVERR, 0xffffffff)]*3
    assert len(errors) in range(1, 4) # Up to one per command.

# Writes -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("w_first",   [False, True])
@pytest.mark.parametrize("w_beats",   [0, 2, 100])
@pytest.mark.parametrize("aw_accept", [False, True])
@pytest.mark.parametrize("full",      [False, True])
def test_write_timeout(full, aw_accept, w_beats, w_first):
    # Slave accepting some commands/datas and then stuck.
    dut, master, (slave, _) = get_dut(full)
    writes = [(5, 3), (2, 0), (9, 1)] if full else [(None, 0)]*3 # ID, Length.
    beats, errors = [], []

    def aw_generator():
        if w_first:
            for _ in range(4):
                yield
        yield from send(master.aw, [
            {"addr": 0x40*n, **({"id": id, "len": length} if full else {})} for n, (id, length) in enumerate(writes)])

    def w_generator():
        if not w_first:
            for _ in range(4):
                yield
        yield from send(master.w, [
            {"data": i, "strb": 0xf, "last": i == length} for _, length in writes for i in range(length + 1)])

    @passive
    def slave_generator():
        count = 0
        yield slave.aw.ready.eq(aw_accept)
        yield slave.w.ready.eq(w_beats != 0)
        while True:
            yield
            if (yield slave.w.valid) and (yield slave.w.ready):
                count += 1
                if count == w_beats:
                    yield slave.w.ready.eq(0)

    run_simulation(dut, [
        aw_generator(), w_generator(), slave_generator(), count_errors(dut, errors),
        receive(master.b, ["id", "resp"] if full else ["resp"], beats, count=len(writes)),
    ])
    assert beats == [(id, RESP_SLVERR) if full else (RESP_SLVERR,) for id, _ in writes]
    assert len(errors) in range(1, 4) # Up to one per command.

# No Timeout/Recovery ------------------------------------------------------------------------------

@pytest.mark.parametrize("full", [False, True])
def test_no_timeout_and_recovery(full):
    # Slave 0 is stuck, slave 1 responds just in time and has to be accessible after the timeouts.
    dut, master, (_, slave) = get_dut(full)
    count = 4
    beats, errors = [], []

    @passive
    def slave_generator():
        while True:
            yield slave.ar.ready.eq(1)
            yield
            while not (yield slave.ar.valid):
                yield
            yield slave.ar.ready.eq(0)
            for _ in range(CYCLES - 4):
                yield
            yield slave.r.data.eq(0x5a5a5a5a)
            yield slave.r.last.eq(1)
            yield slave.r.valid.eq(1)
            yield
            while not (yield slave.r.ready):
                yield
            yield slave.r.valid.eq(0)

    run_simulation(dut, [
        send(master.ar, [{"addr": 0x1000*(1 - (n % 2))} for n in range(2*count)]),
        receive(master.r, ["resp", "data"], beats, count=2*count),
        slave_generator(), count_errors(dut, errors),
    ])
    assert beats == [(RESP_OKAY, 0x5a5a5a5a), (RESP_SLVERR, 0xffffffff)]*count
    assert len(errors) == count


@pytest.mark.parametrize("full", [False, True])
def test_no_timeout_on_response_with_command(full):
    # Responses in the same cycle as their command must not be seen as outstanding commands.
    dut, master, (slave, _) = get_dut(full)
    beats, errors = [], []
    dut.comb += [
        slave.ar.ready.eq(slave.r.ready),
        slave.r.valid.eq(slave.ar.valid),
        slave.r.last.eq(1),
        slave.aw.ready.eq(slave.b.ready & slave.w.valid),
        slave.w.ready.eq(slave.b.ready & slave.aw.valid),
        slave.b.valid.eq(slave.aw.valid & slave.w.valid),
    ]
    run_simulation(dut, [
        send(master.ar, [{"addr": 4*n} for n in range(3)]),
        send(master.aw, [{"addr": 4*n} for n in range(3)]),
        send(master.w,  [{"last": 1} for n in range(3)]),
        receive(master.r, ["resp"], beats, count=3),
        receive(master.b, ["resp"], [],    count=3),
        count_errors(dut, errors),
    ])
    assert beats  == [(RESP_OKAY,)]*3
    assert errors == []
