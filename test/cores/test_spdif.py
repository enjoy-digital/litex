# SPDX-License-Identifier: BSD-2-Clause

from migen import Module
from migen.sim import run_simulation

from litex.soc.cores.audio.pcm import PCM
from litex.soc.cores.audio.spdif import SPDIFTransmitter
from litex.soc.interconnect import csr_bus


def read_subframe(output, previous, preamble):
    symbols = []
    for _ in range(64):
        yield
        yield
        symbols.append((yield output))
    assert symbols[:8] == [int(bit) ^ previous for bit in preamble]

    previous = symbols[7]
    payload = 0
    for index in range(28):
        first, second = symbols[8 + 2 * index:10 + 2 * index]
        assert first != previous
        payload |= (first ^ second) << index
        previous = second
    assert payload & 0xff == 0
    assert (payload >> 24) & 3 == 0  # Valid PCM, no user bit.
    assert bin(payload).count("1") % 2 == 0
    return (payload >> 8) & 0xffff, (payload >> 26) & 1, previous


def test_spdif_stereo_frames_and_block_wrap():
    dut = SPDIFTransmitter()

    def playback():
        previous = 0
        for frame in range(193):
            valid = frame in (0, 192)
            yield dut.sink.valid.eq(valid)
            yield dut.sink.sample.eq(0xabcd1234)
            for right in (False, True):
                preamble = "11100100" if right else "11101000" if frame % 192 == 0 else "11100010"
                sample, channel_status, previous = yield from read_subframe(dut.output, previous, preamble)
                assert sample == ((0xabcd if right else 0x1234) if valid else 0)
                assert channel_status == (frame in (2, 25, 33))

    run_simulation(dut, {"audio": playback()}, clocks={"audio": 10})


def test_spdif_can_run_in_sys_domain():
    dut = SPDIFTransmitter(clock_domain="sys")

    def check_preamble():
        symbols = []
        for _ in range(8):
            yield
            yield
            symbols.append((yield dut.output))
        assert symbols == [1, 1, 1, 0, 1, 0, 0, 0]

    run_simulation(dut, check_preamble())


def test_pcm_csr_to_spdif_across_clock_domains():
    dut = Module()
    dut.submodules.pcm = pcm = PCM(fifo_depth=4)
    dut.submodules.transmitter = transmitter = SPDIFTransmitter()
    dut.comb += pcm.playback.connect(transmitter.sink)
    bus = csr_bus.Interface(data_width=32)
    dut.submodules.bank = csr_bus.CSRBank([pcm.sample, pcm.ready], bus=bus)

    # More than three FIFO depths force wraparound. Different channel patterns expose swaps.
    first = [(0x4100 + index, 0xbe00 - index) for index in range(13)]
    second = [(0x2200 + index, 0xd500 - index) for index in range(5)]
    resume = False
    stalled = False

    def write_frames(samples):
        nonlocal stalled
        for left, right in samples:
            for _ in range(1024):
                # Allow the CSR bank's registered read data to follow the address.
                yield bus.adr.eq(1)
                yield
                if (yield from bus.read(1)) == 1:
                    break
                stalled = True
                yield
            else:
                raise AssertionError("PCM playback FIFO never became ready")
            yield from bus.write(0, left | right << 16)
            yield

    def producer():
        yield from write_frames(first)
        assert stalled, "The initial burst did not fill the playback FIFO"
        for _ in range(16384):
            if resume:
                break
            yield
        else:
            raise AssertionError("The transmitter did not drain the playback FIFO")
        yield from write_frames(second)

    def consumer():
        nonlocal resume
        previous = 0
        frame = 0
        silence = (0, 0)

        def read_frame():
            nonlocal previous, frame
            preamble = "11101000" if frame % 192 == 0 else "11100010"
            left, _, previous = yield from read_subframe(transmitter.output, previous, preamble)
            right, _, previous = yield from read_subframe(transmitter.output, previous, "11100100")
            frame += 1
            return left, right

        def read_burst(samples):
            # The first frame can be silent while samples cross into the audio domain.
            for _ in range(4):
                actual = yield from read_frame()
                if actual != silence:
                    break
            assert actual == samples[0]
            for expected in samples[1:]:
                assert (yield from read_frame()) == expected

        yield from read_burst(first)
        for _ in range(3):
            assert (yield from read_frame()) == silence
        resume = True
        yield from read_burst(second)
        for _ in range(2):
            assert (yield from read_frame()) == silence

    run_simulation(dut, {"sys": producer(), "audio": consumer()}, clocks={"sys": 6, "audio": 10})
