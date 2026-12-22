#
# This file is part of LiteX.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

"""AXI/AXI-Lite Timeouts for LiteX"""

from migen import *

from litex.gen import *
from litex.gen.genlib.misc import WaitTimer

from litex.soc.interconnect import stream

from litex.soc.interconnect.axi.axi_common import *

# AXI Timeout Base ---------------------------------------------------------------------------------

class _AXITimeoutBase(LiteXModule):
    """AXI/AXI-Lite Timeout logic

    A timeout occurs when the slave does not accept a command/data or does not respond to an accepted
    command during ``cycles`` cycles. The blocked command and all the outstanding ones of the channel
    are then completed with SLVERR responses, with the ID and the number of beats expected by the
    master on AXI. The next commands are not affected.

    The IDs/lengths of up to ``max_requests`` outstanding commands are tracked: above, only the
    commands/datas not accepted time out. Responses are supposed to be returned in order.

    A slave still responding after its timeout is not supported (the late response would be taken as
    the response of the next command): ``cycles`` has to be larger than its response time.
    """
    def __init__(self, master, cycles, axi_full, max_requests=32):
        self.error = Signal()

        # # #

        self.wr_error = Signal()
        self.rd_error = Signal()
        self.comb += self.error.eq(self.wr_error | self.rd_error)

        self.wr_timer = WaitTimer(cycles)
        self.rd_timer = WaitTimer(cycles)

        self.add_write_timeout(master, axi_full, max_requests)
        self.add_read_timeout(master,  axi_full, max_requests)

    def add_requests_tracking(self, name, ax, layout, ax_done, resp_done, max_requests):
        # Outstanding commands. A response can come in the same cycle as its command.
        count = Signal((10, True))
        lost  = Signal() # Commands not tracked.
        self.sync += count.eq(count + ax_done - resp_done)
        if not layout:
            return count, lost, None
        fifo = stream.SyncFIFO(layout, max_requests)
        self.add_module(name=name, module=fifo)
        self.comb += [
            fifo.sink.valid.eq(ax_done & (fifo.source.valid | ~resp_done)),
            *[getattr(fifo.sink, field).eq(getattr(ax, field)) for field, _ in layout],
            fifo.source.ready.eq(resp_done),
        ]
        self.sync += [
            If(fifo.sink.valid & ~fifo.sink.ready,
                lost.eq(1)
            ).Elif(count == 0,
                lost.eq(0)
            )
        ]
        return count, lost, fifo

    def add_write_timeout(self, master, axi_full, max_requests):
        aw, w, b = master.aw, master.w, master.b
        aw_done  = aw.valid & aw.ready
        w_done   = w.valid  & w.ready & (w.last if axi_full else 1)
        b_done   = b.valid  & b.ready

        layout = [("id", len(aw.id))] if axi_full else []
        aw_count, lost, fifo = self.add_requests_tracking("wr_requests", aw, layout, aw_done, b_done, max_requests)

        # Completed datas (can be ahead of the commands).
        w_count = Signal((10, True))
        self.sync += w_count.eq(w_count + w_done - b_done)

        # Burst with only a part of its datas transferred.
        w_active = Signal()
        self.sync += If(w.valid & w.ready, w_active.eq(~w.last if axi_full else 0))

        # Commands with their datas, waiting for a response.
        pending = Signal()
        self.comb += pending.eq((aw_count > 0) & (w_count > 0))

        # Command/Data blocked when the timeout occurred.
        aw_stuck = Signal()
        w_stuck  = Signal()

        self.wr_fsm = fsm = FSM(reset_state="WAIT")
        fsm.act("WAIT",
            self.wr_timer.wait.eq(~b.valid & (
                (aw.valid & ~aw.ready) |
                (w.valid  & ~w.ready)  |
                (pending  & ~lost))),
            # done is updated in `sync`, so we must make sure that the slave has not been active
            # during that single cycle, by checking `timer.wait`.
            If(self.wr_timer.done & self.wr_timer.wait,
                self.wr_error.eq(1),
                NextValue(aw_stuck, aw.valid & ~aw.ready),
                NextValue(w_stuck,   w.valid &  ~w.ready),
                NextState("RESPOND")
            )
        )
        fsm.act("RESPOND",
            # Only accept the blocked command/data and their counterparts.
            If(aw_stuck | (w_count > aw_count) | (w_active & (w_count == aw_count)),
                aw.ready.eq(fifo.sink.ready if axi_full else 1)
            ),
            If(w_stuck | w_active | (aw_count > w_count),
                w.ready.eq(1)
            ),
            If(aw_done, NextValue(aw_stuck, 0)),
            If(w.valid & w.ready, NextValue(w_stuck, 0)),
            If(pending,
                b.valid.eq(1),
                b.resp.eq(RESP_SLVERR),
                *([b.id.eq(fifo.source.id)] if axi_full else []),
            ),
            If((aw_count == 0) & (w_count == 0) & ~aw_stuck & ~w_stuck & ~w_active,
                NextState("WAIT")
            )
        )

    def add_read_timeout(self, master, axi_full, max_requests):
        ar, r   = master.ar, master.r
        ar_done = ar.valid & ar.ready
        r_done  = r.valid  & r.ready & (r.last if axi_full else 1)

        layout = [("id", len(ar.id)), ("len", len(ar.len))] if axi_full else []
        ar_count, lost, fifo = self.add_requests_tracking("rd_requests", ar, layout, ar_done, r_done, max_requests)

        if axi_full:
            # Beats already returned for the first outstanding command.
            beat = Signal(len(ar.len))
            self.sync += [
                If(r.valid & r.ready,
                    beat.eq(beat + 1),
                    If(r.last, beat.eq(0))
                )
            ]

        # Command blocked when the timeout occurred.
        ar_stuck = Signal()

        self.rd_fsm = fsm = FSM(reset_state="WAIT")
        fsm.act("WAIT",
            self.rd_timer.wait.eq(~r.valid & (
                (ar.valid & ~ar.ready) |
                ((ar_count > 0) & ~lost))),
            If(self.rd_timer.done & self.rd_timer.wait,
                self.rd_error.eq(1),
                NextValue(ar_stuck, ar.valid & ~ar.ready),
                NextState("RESPOND")
            )
        )
        fsm.act("RESPOND",
            # Only accept the blocked command.
            If(ar_stuck,
                ar.ready.eq(fifo.sink.ready if axi_full else 1)
            ),
            If(ar_done, NextValue(ar_stuck, 0)),
            If(ar_count > 0,
                r.valid.eq(1),
                r.resp.eq(RESP_SLVERR),
                r.data.eq(2**len(r.data) - 1),
                *([
                    r.id.eq(fifo.source.id),
                    r.last.eq((beat == fifo.source.len) | ~fifo.source.valid),
                ] if axi_full else []),
            ),
            If((ar_count == 0) & ~ar_stuck,
                NextState("WAIT")
            )
        )
