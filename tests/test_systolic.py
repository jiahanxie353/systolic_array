"""Original array cases and SRAM functionality checks in one cocotb suite."""
from pathlib import Path
import os
import random
import subprocess
import sys

import cocotb
from cocotb.triggers import Edge, ReadOnly, Timer
from cocotb.utils import get_sim_time

SIZE = 4
EXPECTED_COMPUTE_CYCLES = 10
CLOCK_PERIOD_NS = 20
ZERO_ADDR = 15
INPUT_MAX = (1 << 32) - 1
OUTPUT_MASK = (1 << 64) - 1
_timing = None
BASE = [
    [1, 2, 3, 4],
    [5, 6, 7, 8],
    [9, 10, 11, 12],
    [13, 14, 15, 16],
]
IDENTITY = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
ZEROS = [[0] * SIZE for _ in range(SIZE)]
ONES = [[1] * SIZE for _ in range(SIZE)]


def matrix_product(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(SIZE))
             for j in range(SIZE)] for i in range(SIZE)]


def pack(values):
    return sum(value << (32 * i) for i, value in enumerate(values))


class TimingMonitor:
    """Observe DUT signal edges independently of the clock-driving helper."""

    def __init__(self):
        self.rise_ps = None
        self.rises = 0
        self.done_rise_ps = None
        self.done_width_ps = None

    async def watch_clock(self, dut):
        previous_edge_ps = None
        previous_level = None
        while True:
            await Edge(dut.clk)
            now = get_sim_time(unit="ps")
            level = int(dut.clk.value)
            if previous_edge_ps is not None:
                width = now - previous_edge_ps
                phase = "high" if previous_level else "low"
                assert width == CLOCK_PERIOD_NS * 500, (
                    f"clock {phase} phase: {width / 1000} ns, "
                    f"expected {CLOCK_PERIOD_NS / 2} ns"
                )
            if level:
                if self.rise_ps is not None:
                    period = now - self.rise_ps
                    assert period == CLOCK_PERIOD_NS * 1000, (
                        f"clock period: {period / 1000} ns, expected {CLOCK_PERIOD_NS} ns"
                    )
                self.rise_ps = now
                self.rises += 1
            previous_edge_ps, previous_level = now, level

    async def watch_done(self, dut):
        while True:
            await Edge(dut.done)
            await ReadOnly()
            # Ignore initialization before the first clock edge.
            if self.rise_ps is None:
                continue
            now = get_sim_time(unit="ps")
            assert now == self.rise_ps, "done changed between rising clock edges"
            if int(dut.done.value):
                self.done_rise_ps = now
                self.done_width_ps = None
            elif self.done_rise_ps is not None:
                self.done_width_ps = now - self.done_rise_ps
                assert self.done_width_ps == CLOCK_PERIOD_NS * 1000, (
                    f"done pulse: {self.done_width_ps / 1000} ns, "
                    f"expected one {CLOCK_PERIOD_NS} ns clock period"
                )


async def tick(dut, *, after_rise=None, **signals):
    # 20 ns clock. OpenRAM captures at rising, operates at falling, then
    # returns data after DELAY=3 ns. Return 4 ns after the falling edge.
    for name, value in signals.items():
        getattr(dut, name).value = value
    await Timer(6, unit="ns")
    dut.clk.value = 1
    await Timer(2, unit="ns")
    early = (dut.a_dout.value, dut.b_dout.value)
    if after_rise:
        for name, value in after_rise.items():
            getattr(dut, name).value = value
    await Timer(8, unit="ns")
    dut.clk.value = 0
    await Timer(4, unit="ns")
    return early


async def initialize(dut):
    global _timing
    for name in ("clk", "rst", "start", "a_csb", "a_web", "a_addr", "a_din",
                 "b_csb", "b_web", "b_addr", "b_din"):
        getattr(dut, name).value = 0
    _timing = TimingMonitor()
    cocotb.start_soon(_timing.watch_clock(dut))
    cocotb.start_soon(_timing.watch_done(dut))
    await tick(dut, rst=1, a_csb=1, b_csb=1, a_web=1, b_web=1)
    await tick(dut)
    await write_pair(dut, ZERO_ADDR, 0, ZERO_ADDR, 0)
    await read_pair(dut, ZERO_ADDR, ZERO_ADDR)


async def write_pair(dut, a_addr, a, b_addr, b):
    await tick(dut, a_csb=0, b_csb=0, a_web=0, b_web=0,
               a_addr=a_addr, b_addr=b_addr, a_din=a, b_din=b)


async def read_pair(dut, a_addr, b_addr):
    await tick(dut, a_csb=0, b_csb=0, a_web=1, b_web=1,
               a_addr=a_addr, b_addr=b_addr)
    return int(dut.a_dout.value), int(dut.b_dout.value)


async def run_case(dut, name, a, b, *, a_base=0, b_base=0, reload=True):
    """Run the original matrix checks, sourcing every operand from SRAM."""
    await tick(dut, rst=1, start=0, a_csb=1, b_csb=1)
    if reload:
        for k in range(SIZE):
            await write_pair(dut, a_base+k, pack([a[i][k] for i in range(SIZE)]),
                             b_base+k, pack(b[k]))
    # Flush skew registers using an actual SRAM zero-word read.
    await read_pair(dut, ZERO_ADDR, ZERO_ADDR)
    await reset_dut(dut)
    # The first word is requested on start acceptance; SRAM returns it before
    # compute cycle 1. Subsequent reads are issued one cycle ahead of sampling.
    await tick(dut, rst=0, start=1, a_addr=a_base, b_addr=b_base)
    accepted_at_ps = _timing.rise_ps
    accepted_edge = _timing.rises
    assert int(dut.done.value) == 0, f"{name}: done asserted on start acceptance"
    for cycle in range(EXPECTED_COMPUTE_CYCLES):
        expected_a = pack([a[i][cycle] for i in range(SIZE)]) if cycle < SIZE else 0
        expected_b = pack(b[cycle]) if cycle < SIZE else 0
        assert int(dut.a_dout.value) == expected_a, f"{name}: activation cycle {cycle+1}"
        assert int(dut.b_dout.value) == expected_b, f"{name}: weight cycle {cycle+1}"
        await tick(dut, start=0,
                   a_addr=a_base+cycle+1 if cycle < SIZE-1 else ZERO_ADDR,
                   b_addr=b_base+cycle+1 if cycle < SIZE-1 else ZERO_ADDR)
        compute_cycle = cycle + 1
        elapsed_ps = _timing.rise_ps - accepted_at_ps
        expected_done = int(compute_cycle == EXPECTED_COMPUTE_CYCLES)
        actual_done = int(dut.done.value)
        dut._log.info("%s: compute cycle %d/%d, done=%d expected=%d",
                      name, compute_cycle, EXPECTED_COMPUTE_CYCLES, actual_done, expected_done)
        assert actual_done == expected_done, f"{name}: done on cycle {compute_cycle}"
        assert _timing.rises - accepted_edge == compute_cycle, (
            f"{name}: expected compute edge {compute_cycle}"
        )
        assert elapsed_ps == compute_cycle * CLOCK_PERIOD_NS * 1000, (
            f"{name}: compute cycle {compute_cycle} at {elapsed_ps / 1000} ns, "
            f"expected {compute_cycle * CLOCK_PERIOD_NS} ns after start"
        )

    expected_latency_ps = EXPECTED_COMPUTE_CYCLES * CLOCK_PERIOD_NS * 1000
    assert _timing.done_rise_ps == accepted_at_ps + expected_latency_ps, (
        f"{name}: done must rise exactly {EXPECTED_COMPUTE_CYCLES} cycles "
        f"({expected_latency_ps / 1000} ns) after start acceptance"
    )
    dut._log.info("%s: TIMING PASS — done after %d cycles (%d ns), clock period %d ns",
                  name, EXPECTED_COMPUTE_CYCLES,
                  EXPECTED_COMPUTE_CYCLES * CLOCK_PERIOD_NS, CLOCK_PERIOD_NS)

    full_precision = matrix_product(a, b)
    if name.startswith("overflow"):
        assert all(value > OUTPUT_MASK for row in full_precision for value in row)
    # The RTL has no saturation or overflow flag: each sum wraps modulo 2**64.
    expected = [[value & OUTPUT_MASK for value in row] for row in full_precision]
    actual = read_outputs(dut)
    def format_matrix(matrix):
        return "\n".join("  [" + ", ".join(f"{value:20d}" for value in row) + "]"
                         for row in matrix)

    dut._log.info("\n%s\nA:\n%s\n× B:\n%s\nExpected C (64-bit):\n%s\nActual C:\n%s",
                  name, format_matrix(a), format_matrix(b),
                  format_matrix(expected), format_matrix(actual))
    if name.startswith("overflow"):
        dut._log.info("Full precision product before 64-bit wraparound:\n%s",
                      format_matrix(full_precision))
    for i in range(SIZE):
        for j in range(SIZE):
            assert actual[i][j] == expected[i][j], (
                f"{name}: C[{i}][{j}] expected {expected[i][j]}, "
                f"got {actual[i][j]}; A={a}, B={b}"
            )

    await tick(dut)
    assert int(dut.done.value) == 0, f"{name}: done lasted more than one cycle"
    assert _timing.done_width_ps == CLOCK_PERIOD_NS * 1000


@cocotb.test()
async def cycles_test(dut):
    """Verify done stays low for cycles 1–9 and asserts on compute cycle 10."""
    await initialize(dut)
    await run_case(dut, "cycles_test", BASE, IDENTITY)


@cocotb.test()
async def test_identity(dut):
    await initialize(dut)
    a = BASE
    b = IDENTITY
    await run_case(dut, "identity", a, b)


@cocotb.test()
async def test_zeros(dut):
    await initialize(dut)
    a = BASE
    b = ZEROS
    await run_case(dut, "zeros", a, b)


@cocotb.test()
async def test_ones(dut):
    await initialize(dut)
    a = BASE
    b = ONES
    await run_case(dut, "ones", a, b)


@cocotb.test()
async def test_random_1(dut):
    await initialize(dut)
    a = [
        [3, 10, 3, 7],
        [13, 15, 14, 7],
        [0, 2, 3, 9],
        [3, 14, 0, 15],
    ]
    b = [
        [10, 6, 12, 8],
        [11, 11, 12, 2],
        [10, 2, 9, 9],
        [14, 4, 9, 0],
    ]
    await run_case(dut, "random_1", a, b)


@cocotb.test()
async def test_random_2(dut):
    await initialize(dut)
    a = [
        [11, 11, 14, 13],
        [2, 12, 15, 3],
        [13, 15, 12, 8],
        [13, 15, 0, 7],
    ]
    b = [
        [4, 1, 3, 13],
        [15, 4, 15, 7],
        [3, 14, 15, 8],
        [12, 9, 15, 12],
    ]
    await run_case(dut, "random_2", a, b)


@cocotb.test()
async def test_random_3(dut):
    await initialize(dut)
    a = [
        [13, 6, 9, 8],
        [0, 1, 4, 14],
        [15, 11, 6, 8],
        [15, 14, 15, 13],
    ]
    b = [
        [1, 9, 10, 14],
        [3, 14, 8, 14],
        [5, 13, 15, 2],
        [8, 15, 11, 3],
    ]
    await run_case(dut, "random_3", a, b)


@cocotb.test()
async def test_overflow_max(dut):
    await initialize(dut)
    a = [
        [4294967295, 4294967295, 4294967295, 4294967295],
        [4294967295, 4294967295, 4294967295, 4294967295],
        [4294967295, 4294967295, 4294967295, 4294967295],
        [4294967295, 4294967295, 4294967295, 4294967295],
    ]
    b = [
        [4294967295, 4294967295, 4294967295, 4294967295],
        [4294967295, 4294967295, 4294967295, 4294967295],
        [4294967295, 4294967295, 4294967295, 4294967295],
        [4294967295, 4294967295, 4294967295, 4294967295],
    ]
    await run_case(dut, "overflow_max", a, b)


@cocotb.test()
async def test_overflow_power_of_two(dut):
    await initialize(dut)
    a = [
        [2147483648, 2147483648, 2147483648, 2147483648],
        [2147483648, 2147483648, 2147483648, 2147483648],
        [2147483648, 2147483648, 2147483648, 2147483648],
        [2147483648, 2147483648, 2147483648, 2147483648],
    ]
    b = [
        [2147483648, 2147483648, 2147483648, 2147483648],
        [2147483648, 2147483648, 2147483648, 2147483648],
        [2147483648, 2147483648, 2147483648, 2147483648],
        [2147483648, 2147483648, 2147483648, 2147483648],
    ]
    await run_case(dut, "overflow_power_of_two", a, b)


@cocotb.test()
async def test_overflow_random_1(dut):
    await initialize(dut)
    a = [
        [3639097038, 4104508779, 3535528338, 4186293486],
        [3251360142, 3419156099, 3221684968, 4190235211],
        [3399607415, 3648127398, 3753452691, 3480682110],
        [3317130105, 3797903079, 3988415372, 3553571993],
    ]
    b = [
        [3232244418, 3894338613, 4277763628, 3510844969],
        [3699959000, 4236949866, 3503010274, 3845456345],
        [3402544412, 4118398902, 3565083798, 3511879074],
        [3878364767, 4106072805, 4059618782, 3540204750],
    ]
    await run_case(dut, "overflow_random_1", a, b)


@cocotb.test()
async def test_overflow_random_2(dut):
    await initialize(dut)
    a = [
        [3643629302, 4028692615, 3251573437, 3449146375],
        [4057343882, 3378922353, 3331553232, 3966440610],
        [3980152217, 3276609591, 3276163016, 4243480128],
        [3925084827, 3873355521, 4187894587, 3921396941],
    ]
    b = [
        [3481871676, 4289748221, 4223204426, 3587873089],
        [3551702984, 3665723771, 4152390626, 3943679487],
        [4206528021, 3722290325, 3370493779, 4078408757],
        [3294567811, 3641045500, 3593521638, 3318370314],
    ]
    await run_case(dut, "overflow_random_2", a, b)


def read_outputs(dut):
    packed = int(dut.y_out.value)
    return [[(packed >> (64*(SIZE*i+j))) & OUTPUT_MASK
             for j in range(SIZE)] for i in range(SIZE)]


async def step(dut, *, rst=0, start=0, a_addr=ZERO_ADDR, b_addr=ZERO_ADDR):
    """Sample one array cycle; request addresses for the following cycle.

    SRAM data requested on the previous rising edge is consumed this cycle.
    Memory control tests use tick directly to exercise writes and chip selects.
    """
    await tick(dut, rst=rst, start=start, a_csb=0, b_csb=0,
               a_web=1, b_web=1, a_addr=a_addr, b_addr=b_addr)


async def reset_dut(dut):
    for _ in range(4):
        await step(dut, rst=1)
        assert read_outputs(dut) == ZEROS, "reset did not clear outputs"
        assert int(dut.done.value) == 0, "done asserted during reset"


@cocotb.test()
async def test_idle_without_start(dut):
    """Nonzero inputs must not trigger work; completed results stay stable."""
    await initialize(dut)
    await write_pair(dut, 10, pack([7, 8, 9, 10]), 10, pack([11, 12, 13, 14]))
    await write_pair(dut, 11, pack([INPUT_MAX]*SIZE), 11, pack([INPUT_MAX]*SIZE))
    await reset_dut(dut)
    for _ in range(15):
        await step(dut, a_addr=10, b_addr=10)
        assert read_outputs(dut) == ZEROS, "computed without start"
        assert int(dut.done.value) == 0, "done asserted without start"
    await run_case(dut, "idle_setup", BASE, IDENTITY)
    for _ in range(15):
        await step(dut, a_addr=11, b_addr=11)
        assert read_outputs(dut) == BASE, "idle changed completed outputs"
        assert int(dut.done.value) == 0, "idle unexpectedly restarted"


@cocotb.test()
async def test_reset_during_compute(dut):
    """Synchronous reset aborts work, wins over start, and permits recovery."""
    await initialize(dut)
    await write_pair(dut, 10, pack([3]*SIZE), 10, pack([4]*SIZE))
    await reset_dut(dut)
    await step(dut, start=1, a_addr=10, b_addr=10)
    for _ in range(3):
        await step(dut, a_addr=10, b_addr=10)
    assert any(value for row in read_outputs(dut) for value in row), "no work before reset"
    await step(dut, rst=1, start=1)
    assert read_outputs(dut) == ZEROS, "reset did not clear partial results"
    assert int(dut.done.value) == 0, "reset did not cancel completion"
    for _ in range(15):
        await step(dut)
        assert read_outputs(dut) == ZEROS, "aborted operation resumed"
        assert int(dut.done.value) == 0, "aborted operation completed"
    await run_case(dut, "reset_recovery", BASE, IDENTITY)
    # Also clear completed, nonzero results.
    await reset_dut(dut)


@cocotb.test()
async def test_start_behavior(dut):
    """Busy start is ignored; held start is accepted again on returning to IDLE."""
    await initialize(dut)
    await reset_dut(dut)
    await step(dut, start=1)
    # A second pulse during COMPUTE must not restart the ten-cycle counter.
    for cycle in range(10):
        await step(dut, start=int(cycle == 3))
        assert int(dut.done.value) == int(cycle == 9), "busy start changed completion timing"
    for _ in range(12):
        await step(dut)
        assert int(dut.done.value) == 0, "busy start queued another operation"

    await reset_dut(dut)
    await step(dut, start=1)
    for cycle in range(10):
        await step(dut, start=1)
        assert int(dut.done.value) == int(cycle == 9), "held start changed completion timing"
    await step(dut, start=1)  # DONE -> IDLE
    assert int(dut.done.value) == 0
    await step(dut, start=1)  # IDLE -> COMPUTE: level-sensitive start
    assert int(dut.done.value) == 0
    for cycle in range(10):
        await step(dut)
        assert int(dut.done.value) == int(cycle == 9), "held start did not trigger a second operation"


@cocotb.test()
async def memory_read_write_controls_addresses_and_latency(dut):
    await initialize(dut)
    rng = random.Random(217)
    a_words = [rng.getrandbits(128) for _ in range(16)]
    b_words = [rng.getrandbits(128) for _ in range(16)]
    for addr in range(16):
        await write_pair(dut, addr, a_words[addr], 15-addr, b_words[15-addr])
    for addr in reversed(range(16)):
        assert await read_pair(dut, addr, 15-addr) == (a_words[addr], b_words[15-addr])
    # csb=1 inhibits writes, including at both address boundaries.
    for addr in (0, 7, 15):
        await tick(dut, a_csb=1, b_csb=1, a_web=0, b_web=0,
                   a_addr=addr, b_addr=addr, a_din=0, b_din=0)
        assert await read_pair(dut, addr, addr) == (a_words[addr], b_words[addr])
    # web=1 reads even when din changes: no accidental write-through.
    await tick(dut, a_web=1, b_web=1, a_addr=3, b_addr=8, a_din=0, b_din=0)
    assert await read_pair(dut, 3, 8) == (a_words[3], b_words[8])
    # Each SRAM has independent chip select and write enable.
    await tick(dut, a_web=0, b_web=1, a_addr=4, b_addr=9, a_din=7, b_din=11)
    a_words[4] = 7
    assert await read_pair(dut, 4, 9) == (7, b_words[9])
    await tick(dut, a_csb=1, b_csb=0, a_web=0, b_web=0,
               a_addr=4, b_addr=9, a_din=13, b_din=19)
    b_words[9] = 19
    assert await read_pair(dut, 4, 9) == (7, 19)
    # Controls, address and write data are captured on the rising edge.
    await tick(dut, a_csb=0, b_csb=0, a_web=0, b_web=0,
               a_addr=1, b_addr=2, a_din=123, b_din=456,
               after_rise={"a_addr": 10, "b_addr": 11, "a_din": 999, "b_din": 999})
    a_words[1], b_words[2] = 123, 456
    assert await read_pair(dut, 1, 2) == (123, 456)
    assert await read_pair(dut, 10, 11) == (a_words[10], b_words[11])
    early = await tick(dut, a_addr=0, b_addr=15, after_rise={"a_addr": 5, "b_addr": 6})
    for sampled, expected in zip(early, (a_words[0], b_words[15])):
        assert not sampled.is_resolvable or int(sampled) != expected, "read arrived before falling edge"
    assert (int(dut.a_dout.value), int(dut.b_dout.value)) == (a_words[0], b_words[15])
    # Back-to-back reads, all addresses, also prove reads were nondestructive.
    for addr in range(16):
        assert await read_pair(dut, addr, addr) == (a_words[addr], b_words[addr])
    # Reset belongs to the array; it must not clear either SRAM.
    await tick(dut, rst=0)
    await tick(dut, rst=1)
    assert await read_pair(dut, 0, 15) == (a_words[0], b_words[15])


@cocotb.test()
async def test_sram_alignment_and_reuse(dut):
    """Address offsets, sparse routing, and repeated runs without reloading."""
    await initialize(dut)
    for k in range(SIZE):
        a, b = [[0]*SIZE for _ in range(SIZE)], [[0]*SIZE for _ in range(SIZE)]
        a[(k+1) % SIZE][k] = 17
        b[k][(k+2) % SIZE] = 23
        await run_case(dut, f"sram_sparse_{k}", a, b, a_base=8, b_base=4)
        for index in range(SIZE):
            assert await read_pair(dut, 8+index, 4+index) == (
                pack([a[i][index] for i in range(SIZE)]), pack(b[index]))
        await run_case(dut, f"sram_reuse_{k}", a, b, a_base=8, b_base=4, reload=False)


if __name__ == "__main__":
    # Keep Python invocation and make on the same build/test path.
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    subprocess.run(["make", "-C", str(Path(__file__).resolve().parent)], env=env, check=True)
