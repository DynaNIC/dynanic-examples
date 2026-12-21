#!/usr/bin/env python3
# performance_test.py: Measure the DMA throughput the server achieves with the card.
# Copyright (C) DynaNIC Semiconductors, Ltd. - All Rights Reserved
# SPDX-License-Identifier: BSD-3-Clause
# Author: Jan Privara <privara@dyna-nic.com>, December 2026
#
# Unauthorized copying of this file, via any medium is strictly prohibited.
# Proprietary and confidential, additional license terms may apply.

"""Server + card DMA performance test.

Measures the throughput the server achieves with an increasing number of DMA channels. The test
does not depend on the Ethernet ports of the card (no transceivers are needed): the GLS (Gen Loop
Switch) modules in the firmware generate the RX traffic and drop the TX traffic. Run
server_check.py first: it lists the server properties that limit the throughput.

Tests:
    T2  RX DMA: GLS generator -> RX DMA -> ndp-read (one reader per channel and core).
    T3  TX DMA: ndp-generate (one generator per channel and core) -> TX DMA -> GLS black hole.

The tests use one physical core per DMA channel on the NUMA node of the card and go up to the
number of usable local cores. Results are printed and stored in a JSON report.

Requirements: root, python package `nfb`, tools ndp-read, ndp-generate and taskset, and
server_check.py in the same directory (shared helpers).
Optional tools: nfb-info, nfb-dma (DMA counters when pynfb queue stats are not available).

Exit codes: 0 = the test completed, 1 = a measurement failed, 2 = a precondition failed,
130 = interrupted.

Example:
    sudo python3 performance_test.py -d /dev/nfb0
    sudo python3 performance_test.py -d /dev/nfb0 --mode full
"""

import argparse
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True  # run as root: do not leave a root-owned __pycache__ next to the scripts

from server_check import (  # noqa: E402
    EXIT_MEASUREMENT_ERROR, EXIT_OK, GLS_COMPATIBLE, MeasurementError, PreconditionError, Report,
    card_identity, card_numa_node, check_base_preconditions, dma_channel_caps, dma_type,
    fdt_compatibles, fmt_cpulist, gls_nodes, normalize_device, numa_nodes, open_card, parse_int_list,
    print_footer, print_header, progress, run_cmd, run_main, start_report, usable_local_cores,
)

VERSION = "1.0.0"

GLS_CLK_FREQ = 200_000_000  # [Hz] fixed assumption, stated in the report header
CRC_LEN = 4                 # [B] the generators send frames without CRC, it is added by the MAC
SM_CYCLES = 3               # speed meter measurements averaged per point

QUICK_SIZES = [64, 128, 256, 512, 1024, 1518]
FULL_SIZES = list(range(64, 1518, 128)) + [1518]
MODE_DEFAULTS = {
    "quick": {"sizes": QUICK_SIZES, "duration": 3.0},
    "full": {"sizes": FULL_SIZES, "duration": 5.0},
}


# ==============================================================================
# Setup: card, NUMA node and cores used by the tests
# ==============================================================================

def dma_setup(report, dev, args, pci_addrs):
    """Print the setup the tests run with and return the test context."""
    compats = fdt_compatibles(dev)
    card, project, _build = card_identity(dev, args.device)
    rx_q, tx_q = len(dev.ndp.rx), len(dev.ndp.tx)
    gls = gls_nodes(dev, compats)
    nodes = numa_nodes()
    node = card_numa_node(pci_addrs, nodes)
    cores, cpu0_excluded = usable_local_cores(node, nodes)
    cap_rx, cap_tx = dma_channel_caps(rx_q, tx_q, len(cores), len(gls))
    ctx = dict(pci=pci_addrs, card=card, dma=dma_type(compats), rx_queues=rx_q, tx_queues=tx_q,
               gls_count=len(gls), node=node, cores=cores, cap_rx=cap_rx, cap_tx=cap_tx)

    report.t0_section("Setup", store="setup")
    report.row("Card", card)
    report.row("Firmware", project)
    report.row("DMA", f"{ctx['dma']}, RX {rx_q} / TX {tx_q} queues")
    report.row("GLS modules", f"{len(gls)} ({', '.join(gls)})" if gls else "0")
    report.row("Card NUMA node", node)
    report.row("Usable local cores", f"{len(cores)}: {fmt_cpulist(cores)}" if cores else "0",
               note="one physical core each, core 0 excluded" if cpu0_excluded else "one physical core each")
    report.row("Channel cap", f"RX {cap_rx} / TX {cap_tx}",
               note="limited by local cores" if len(cores) < max(rx_q, tx_q) else None)
    return ctx


# ==============================================================================
# T2 / T3: DMA throughput
# ==============================================================================

def stop_processes(procs, timeout=3.0):
    """Stop processes started in their own session: SIGINT, then SIGTERM, then SIGKILL."""
    procs = [p for p in procs if p is not None]
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        running = [p for p in procs if p.poll() is None]
        if not running:
            return
        for p in running:
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = time.monotonic() + timeout
        for p in running:
            try:
                p.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass


class DmaStats:
    """Reads per-queue DMA counters: pynfb queue stats, falls back to the nfb-dma tool."""

    def __init__(self, dev, device_path):
        self.dev = dev
        self.path = device_path
        self.use_pynfb = None

    @staticmethod
    def _normalize(d):
        if not isinstance(d, dict):
            return None
        pkts = disc = None
        for k, v in d.items():
            kl = str(k).lower()
            if "byte" in kl:
                continue
            if "discard" in kl or "drop" in kl:
                disc = int(v)
            elif any(s in kl for s in ("recei", "pass", "sent", "packets")):
                pkts = int(v)
        return None if pkts is None else (pkts, disc or 0)

    def read(self, direction, ch):
        """(packets, discarded) of an RX ('rx') or TX ('tx') queue."""
        if self.use_pynfb is not False:
            try:
                queues = self.dev.ndp.rx if direction == "rx" else self.dev.ndp.tx
                res = self._normalize(queues[ch].read_stats())
            except Exception:
                res = None
            if res is not None:
                self.use_pynfb = True
                return res
            if self.use_pynfb:
                raise MeasurementError(f"failed to read {direction.upper()} DMA counters of queue {ch}")
            self.use_pynfb = False
        out = run_cmd(["nfb-dma", "-d", self.path, "-r" if direction == "rx" else "-t", "-i", str(ch)])
        if out is None:
            raise MeasurementError("DMA counters not available (neither pynfb queue stats nor nfb-dma work)")
        m = re.search(r"^\s*(?:Received|Sent)\s*:\s*(\d+)", out, re.M)
        if not m:
            raise MeasurementError(f"unexpected nfb-dma output for queue {ch}")
        d = re.search(r"^\s*Discarded\s*:\s*(\d+)", out, re.M)
        return int(m.group(1)), int(d.group(1)) if d else 0

    def snapshot(self, direction, chans):
        res = {}
        for ch in chans:
            t0 = time.monotonic()
            pkts, disc = self.read(direction, ch)
            res[ch] = (pkts, disc, (t0 + time.monotonic()) / 2)
        return res

    @staticmethod
    def rates(s0, s1):
        """Total (packets/s, discarded/s) between two snapshots."""
        pps = dps = 0.0
        for ch, (p0, d0, t0) in s0.items():
            p1, d1, t1 = s1[ch]
            dt = t1 - t0
            if dt > 0:
                pps += (p1 - p0) / dt
                dps += (d1 - d0) / dt
        return pps, dps


class ToolProcess:
    """An NDP tool pinned to one CPU core, running in its own session."""

    def __init__(self, cmd, cpu):
        self.cmd = ["taskset", "-c", str(cpu)] + cmd
        self.err = tempfile.TemporaryFile()
        self.p = subprocess.Popen(self.cmd, stdout=subprocess.DEVNULL, stderr=self.err, start_new_session=True)

    def alive(self):
        return self.p.poll() is None

    def failure(self):
        self.err.seek(0)
        text = self.err.read().decode(errors="replace").strip()
        return f"'{' '.join(self.cmd)}' exited with code {self.p.returncode}" + (f": {text[-300:]}" if text else "")

    def close(self):
        self.err.close()


def stop_tools(tools):
    stop_processes([t.p for t in tools])
    for t in tools:
        t.close()


def check_tools(tools):
    for t in tools:
        if not t.alive():
            raise MeasurementError(t.failure())


class MfbGenerator:
    """MFB generator of a GLS stream (the registers used here, see the ofm MfbGenerator)."""

    _REG_CONTROL = 0x00          # bit 0 = enable, bit 1 = generating
    _REG_LENGTH = 0x04
    _REG_CHANNEL_INCR = 0x08     # bit 8 = bit-reversed channel IDs
    _REG_CHANNEL_MIN_MAX = 0x0C  # [15:0] = minimum, [31:16] = maximum

    def __init__(self, comp):
        self._comp = comp

    @property
    def enabled(self):
        return self._comp.get_bit(self._REG_CONTROL, 0)

    @enabled.setter
    def enabled(self, en):
        self._comp.write32(self._REG_CONTROL, int(en))
        deadline = time.monotonic() + 1.0
        while bool(self.generating) != bool(en) and time.monotonic() < deadline:
            time.sleep(0.001)

    @property
    def generating(self):
        return self._comp.get_bit(self._REG_CONTROL, 1)

    @property
    def frame_length(self):
        return self._comp.read32(self._REG_LENGTH)

    @frame_length.setter
    def frame_length(self, length):
        self._comp.write32(self._REG_LENGTH, length)

    @property
    def minimum_channel(self):
        return self._comp.read32(self._REG_CHANNEL_MIN_MAX) & 0xFFFF

    @minimum_channel.setter
    def minimum_channel(self, ch):
        self._comp.write32(self._REG_CHANNEL_MIN_MAX, (self.maximum_channel << 16) | (ch & 0xFFFF))

    @property
    def maximum_channel(self):
        return self._comp.read32(self._REG_CHANNEL_MIN_MAX) >> 16

    @maximum_channel.setter
    def maximum_channel(self, ch):
        self._comp.write32(self._REG_CHANNEL_MIN_MAX, ((ch & 0xFFFF) << 16) | self.minimum_channel)

    @property
    def channel_increment_reversed(self):
        return self._comp.get_bit(self._REG_CHANNEL_INCR, 8)

    @channel_increment_reversed.setter
    def channel_increment_reversed(self, reverse):
        self._comp.set_bit(self._REG_CHANNEL_INCR, 8, reverse)


class SpeedMeter:
    """Speed meter of a GLS stream, lightweight mode (ticks, status, bytes, clear registers)."""

    _REG_TICKS = 0x00
    _REG_STATUS = 0x04  # bit 0 = measurement done
    _REG_BYTES = 0x08
    _REG_CLEAR = 0x0C

    def __init__(self, comp):
        self._comp = comp

    def clear_data(self):
        self._comp.write32(self._REG_CLEAR, 1)

    def measure(self, to=0.1, f=GLS_CLK_FREQ):
        """Return (bps, None); 0 bps when no data pass within 10 timeouts."""
        for _ in range(10):
            if self._comp.read32(self._REG_TICKS):
                break
            time.sleep(to)
        else:
            return 0.0, None
        while not self._comp.get_bit(self._REG_STATUS, 0):
            time.sleep(to)
        ticks = self._comp.read32(self._REG_TICKS)
        return self._comp.read32(self._REG_BYTES) * 8 * f / ticks, None


class GlsStream:
    """left2right (l2r) or right2left (r2l) half of a GLS: generator mux, loopback mux, generator, speed meter."""

    def __init__(self, dev, node, comp, gen_name, tx_sm_name, gen_mux, loop_mux, has_sm):
        self._comp = comp
        self._gen_mux = gen_mux
        self._loop_mux = loop_mux
        self.gen = MfbGenerator(dev.comp_open(node.get_subnode(gen_name)))
        self.tx_sm = SpeedMeter(dev.comp_open(node.get_subnode(tx_sm_name))) if has_sm else None

    @property
    def mux_generator(self):
        """0 = RX stream, 1 = MFB generator, 2 = frame player"""
        return self._comp.read32(self._gen_mux)

    @mux_generator.setter
    def mux_generator(self, n):
        self._comp.write32(self._gen_mux, n)

    @property
    def mux_loopback(self):
        """0 = output of the generator mux, 1 = input of the other stream (loopback)"""
        return self._comp.read32(self._loop_mux)

    @mux_loopback.setter
    def mux_loopback(self, n):
        self._comp.write32(self._loop_mux, n)


class GenLoopSwitch:
    """GEN_LOOP_SWITCH firmware component (the subset of the ofm GenLoopSwitch used here)."""

    _REG_MUX_A = 0x00  # loopback mux, l2r
    _REG_MUX_B = 0x04  # loopback mux, r2l
    _REG_MUX_C = 0x08  # generator mux, l2r
    _REG_MUX_D = 0x0C  # generator mux, r2l

    def __init__(self, dev, index):
        node = dev.fdt_get_compatible(GLS_COMPATIBLE)[index]
        comp = dev.comp_open(node)
        # Older firmware has no speed meters (all of them or none)
        self.speedmeters_exist = node.exist_subnode("l2r_tx_speed_meter")
        self.l2r = GlsStream(dev, node, comp, "mfb_gen2dma", "l2r_tx_speed_meter",
                             self._REG_MUX_C, self._REG_MUX_A, self.speedmeters_exist)
        self.r2l = GlsStream(dev, node, comp, "mfb_gen2eth", "r2l_tx_speed_meter",
                             self._REG_MUX_D, self._REG_MUX_B, self.speedmeters_exist)


class GlsControl:
    """GLS modules: muxes, generators and speed meters. Restores the original mux state."""

    def __init__(self, dev, count):
        self.units = [GenLoopSwitch(dev, i) for i in range(count)]
        self.saved = [(g.l2r.mux_generator, g.l2r.mux_loopback, g.r2l.mux_generator, g.r2l.mux_loopback)
                      for g in self.units]
        self.has_sm = all(g.speedmeters_exist for g in self.units)

    def stop_generators(self):
        for g in self.units:
            g.l2r.gen.enabled = False
            g.r2l.gen.enabled = False
        deadline = time.monotonic() + 1.0
        for g in self.units:
            for gen in (g.l2r.gen, g.r2l.gen):
                while gen.generating and time.monotonic() < deadline:
                    time.sleep(0.01)

    def setup_rx(self):
        """HW Gen -> RX DMA (as gls_mod.py dma_rx)"""
        for g in self.units:
            g.l2r.mux_loopback = 0
            g.l2r.mux_generator = 1

    def setup_tx(self):
        """TX DMA -> Black Hole (as gls_mod.py dma_tx)"""
        for g in self.units:
            g.l2r.mux_loopback = 0
            g.r2l.mux_generator = 1

    def restore(self):
        self.stop_generators()
        for g, (l2r_gen, l2r_loop, r2l_gen, r2l_loop) in zip(self.units, self.saved):
            g.l2r.mux_generator = l2r_gen
            g.l2r.mux_loopback = l2r_loop
            g.r2l.mux_generator = r2l_gen
            g.r2l.mux_loopback = r2l_loop


def channel_counts(cap, override=None):
    if override:
        return sorted({c for c in override if 1 <= c <= cap})
    counts = []
    c = 1
    while c < cap:
        counts.append(c)
        c *= 2
    if cap >= 1:
        counts.append(cap)
    return counts


def select_channels(k, queues, groups):
    """Spread k channels round-robin over the GLS streams: [(gls index, channel in stream, global channel)].

    Each GLS stream handles a contiguous block of queues // groups DMA channels (as in gls_mod.py).
    """
    per = queues // groups
    return [(j % groups, j // groups, (j % groups) * per + j // groups) for j in range(k)]


def point_result(k, size, pps, dps=None):
    res = {
        "channels": k,
        "frame_size": size,
        "mpps": round(pps / 1e6, 3),
        "gbps": round(pps * size * 8 / 1e9, 3),
    }
    if dps is not None:
        total = pps + dps
        res["discard_pct"] = round(100.0 * dps / total, 2) if total > 0 else 0.0
    return res


def measure_rx_point(gls, stats, sel, k, size, duration, warmup):
    gen_len = size - CRC_LEN
    active = {}
    for g, local, _ch in sel:
        active.setdefault(g, []).append(local)
    chans = [ch for _g, _l, ch in sel]
    offered_bps = None
    try:
        for gi, locals_ in active.items():
            gen = gls.units[gi].l2r.gen
            gen.frame_length = gen_len
            gen.minimum_channel = min(locals_)
            gen.maximum_channel = max(locals_)
            gen.channel_increment_reversed = False
            gen.enabled = True
        time.sleep(warmup)
        s0 = stats.snapshot("rx", chans)
        time.sleep(duration)
        s1 = stats.snapshot("rx", chans)
        if gls.has_sm:
            offered_bps = 0.0
            for gi in active:
                sm = gls.units[gi].l2r.tx_sm
                vals = []
                for _ in range(SM_CYCLES):
                    sm.clear_data()
                    vals.append(sm.measure(f=GLS_CLK_FREQ)[0])
                offered_bps += sum(vals) / len(vals)
    finally:
        gls.stop_generators()
    time.sleep(0.5)  # let the DMA drain
    pps, dps = DmaStats.rates(s0, s1)
    res = point_result(k, size, pps, dps)
    if offered_bps is not None:
        offered_pps = offered_bps / (gen_len * 8)
        res["offered_mpps"] = round(offered_pps / 1e6, 3)
        res["offered_gbps"] = round(offered_pps * size * 8 / 1e9, 3)
    return res


def run_t2(report, ctx, dev, gls, stats, args, sizes, duration):
    report.test_header("T2", "RX DMA  (GLS generator -> RX DMA -> ndp-read)")
    counts = channel_counts(ctx["cap_rx"], args.channels)
    t2 = {"counts": counts, "sizes": sizes, "points": []}
    report.data["t2"] = t2
    groups = len(gls.units)
    extra = shlex.split(args.ndp_read_args)
    error = None
    gls.setup_rx()
    try:
        for k in counts:
            sel = select_channels(k, ctx["rx_queues"], groups)
            readers = []
            try:
                for j, (_g, _l, ch) in enumerate(sel):
                    readers.append(ToolProcess(["ndp-read", "-d", args.device, "-i", str(ch)] + extra,
                                               ctx["cores"][j]))
                time.sleep(1.0)
                check_tools(readers)
                for size in sizes:
                    progress(f"T2 RX: {k} channel(s), {size} B ...")
                    pt = measure_rx_point(gls, stats, sel, k, size, duration, args.warmup)
                    check_tools(readers)
                    pt["dma_channels"] = [ch for _g, _l, ch in sel]
                    pt["cores"] = ctx["cores"][:k]
                    t2["points"].append(pt)
            finally:
                stop_tools(readers)
    except MeasurementError as e:
        error = str(e)
    finally:
        gls.restore()

    if error:
        report.error(f"T2 aborted: {error}")
    points = {(p["channels"], p["frame_size"]): p for p in t2["points"]}
    offered = None
    if gls.has_sm and counts:
        offered = {s: points[(counts[-1], s)].get("offered_gbps") for s in sizes if (counts[-1], s) in points}
    print_table(report, "Throughput [Gbps]", points, counts, sizes, "gbps", "{:.2f}", extra=offered)
    if offered:
        report.line()
        report.line(f" * offered = rate at the GLS generator output (speed meter), {counts[-1]}-channel run")
    return error


def run_t3(report, ctx, gls, stats, args, sizes, duration):
    report.test_header("T3", "TX DMA  (ndp-generate -> TX DMA -> black hole)")
    counts = channel_counts(ctx["cap_tx"], args.channels)
    t3 = {"counts": counts, "sizes": sizes, "points": []}
    report.data["t3"] = t3
    groups = len(gls.units)
    extra = shlex.split(args.ndp_generate_args)
    error = None
    gls.setup_tx()
    try:
        for k in counts:
            sel = select_channels(k, ctx["tx_queues"], groups)
            chans = [ch for _g, _l, ch in sel]
            for size in sizes:
                progress(f"T3 TX: {k} channel(s), {size} B ...")
                gens = []
                try:
                    for j, ch in enumerate(chans):
                        gens.append(ToolProcess(["ndp-generate", "-d", args.device, "-s", str(size - CRC_LEN),
                                                 "-i", str(ch)] + extra, ctx["cores"][j]))
                    time.sleep(args.warmup)
                    check_tools(gens)
                    s0 = stats.snapshot("tx", chans)
                    time.sleep(duration)
                    s1 = stats.snapshot("tx", chans)
                    check_tools(gens)
                finally:
                    stop_tools(gens)
                pps, _dps = DmaStats.rates(s0, s1)
                pt = point_result(k, size, pps)
                pt["dma_channels"] = chans
                pt["cores"] = ctx["cores"][:k]
                t3["points"].append(pt)
                time.sleep(0.2)
    except MeasurementError as e:
        error = str(e)
    finally:
        gls.restore()

    if error:
        report.error(f"T3 aborted: {error}")
    points = {(p["channels"], p["frame_size"]): p for p in t3["points"]}
    print_table(report, "Throughput [Gbps]", points, counts, sizes, "gbps", "{:.2f}")
    return error


def print_table(report, title, points, counts, sizes, key, fmt, extra=None):
    """Rows = channel counts, columns = frame sizes; transposed when there are many frame sizes.

    `extra` ({size: value}) is printed as an additional 'offered*' row (or column).
    """
    def cell(k, s):
        p = points.get((k, s))
        if p is None or p.get(key) is None:
            return "-"
        return fmt.format(p[key])

    def ext(s):
        v = (extra or {}).get(s)
        return "-" if v is None else fmt.format(v)

    report.line()
    report.line(f" {title}")
    if len(sizes) <= 6:
        report.line(f"   {'channels':>8}" + "".join(f"{str(s) + 'B':>10}" for s in sizes))
        for k in counts:
            report.line(f"   {k:>8}" + "".join(f"{cell(k, s):>10}" for s in sizes))
        if extra:
            report.line(f"   {'offered*':>8}" + "".join(f"{ext(s):>10}" for s in sizes))
    else:
        header = f"   {'size':>8}" + "".join(f"{str(k) + ' ch':>10}" for k in counts)
        report.line(header + (f"{'offered*':>10}" if extra else ""))
        for s in sizes:
            row = f"   {str(s) + 'B':>8}" + "".join(f"{cell(k, s):>10}" for k in counts)
            report.line(row + (f"{ext(s):>10}" if extra else ""))



# ==============================================================================
# Main
# ==============================================================================

def parse_args():
    parser = argparse.ArgumentParser(
        prog="performance_test.py",
        description="Measure the DMA throughput the server achieves with the card "
                    "(no transceivers needed, uses the GLS modules of the firmware).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes: 0 completed, 1 measurement failed, 2 precondition failed, 130 interrupted.",
    )
    parser.add_argument("-d", "--device", default="/dev/nfb0", help="NFB device (default: /dev/nfb0)")
    parser.add_argument("-m", "--mode", choices=MODE_DEFAULTS.keys(), default="quick",
                        help="quick: 6 frame sizes, 3 s per point; full: 64-1518 B sweep, 5 s per point "
                             "(default: quick)")
    parser.add_argument("-t", "--duration", type=float, help="measurement time per point [s] (overrides mode)")
    parser.add_argument("-s", "--sizes", type=parse_int_list,
                        help="frame sizes incl. CRC, e.g. 64,512,1518 (overrides mode)")
    parser.add_argument("-c", "--channels", type=parse_int_list,
                        help="channel counts to test, e.g. 1,4,8 (default: 1,2,4,... up to the cap)")
    parser.add_argument("--tests", default="t2,t3", help="tests to run, comma separated (default: t2,t3)")
    parser.add_argument("--warmup", type=float, default=1.0, help="time before each measurement [s] (default: 1)")
    parser.add_argument("--ndp-read-args", default="", help="extra arguments for ndp-read, e.g. '-P'")
    parser.add_argument("--ndp-generate-args", default="", help="extra arguments for ndp-generate")
    parser.add_argument("-o", "--output",
                        help="JSON report path (default: ./performance_test_<host>_<time>.json)")
    args = parser.parse_args()

    args.device = normalize_device(args.device)
    args.tests = {t.strip().lower() for t in args.tests.split(",") if t.strip()}
    unknown = args.tests - {"t2", "t3"}
    if unknown:
        parser.error(f"unknown tests: {', '.join(sorted(unknown))}")
    if not args.tests:
        parser.error("no test selected")
    if args.sizes and any(s < 64 or s > 1518 for s in args.sizes):
        parser.error("frame sizes must be within 64..1518 B")
    return args


def run(args, report, start):
    tools = ["taskset"]
    tools += ["ndp-read"] if "t2" in args.tests else []
    tools += ["ndp-generate"] if "t3" in args.tests else []
    check_base_preconditions(args.device, tools)

    mode = MODE_DEFAULTS[args.mode]
    sizes = args.sizes or mode["sizes"]
    duration = args.duration or mode["duration"]
    host, now = start_report(report, args, "performance_test", VERSION)
    report.data["meta"].update(
        mode=args.mode, frame_sizes=sizes, duration_s=duration, warmup_s=args.warmup,
        gls_clock_hz=GLS_CLK_FREQ, rate_layer="L2 incl. CRC", tests=sorted(args.tests),
        ndp_read_args=args.ndp_read_args, ndp_generate_args=args.ndp_generate_args,
    )
    dev, pci = open_card(args.device)
    report.data["meta"]["pci"] = pci

    print_header(report, "Server + card DMA performance test", f"mode: {args.mode}", host, now,
                 args.device, pci, VERSION, assumptions=(
                     f"GLS clock {GLS_CLK_FREQ / 1e6:g} MHz, {duration:g} s per measurement point,",
                     "rates at L2 incl. CRC, frame sizes incl. CRC"))

    ctx = dma_setup(report, dev, args, pci)
    if ctx["gls_count"] == 0:
        raise PreconditionError("no GLS module found in the firmware, T2/T3 cannot run")
    if not ctx["cores"]:
        raise PreconditionError(f"no usable physical cores on NUMA node {ctx['node']}")
    if "t2" in args.tests and ctx["rx_queues"] == 0:
        raise PreconditionError("no RX DMA queues")
    if "t3" in args.tests and ctx["tx_queues"] == 0:
        raise PreconditionError("no TX DMA queues")

    errors = []
    gls = GlsControl(dev, ctx["gls_count"])
    if not gls.has_sm:
        report.line(" NOTE: GLS speed meters not found, the offered rate is not reported")
    stats = DmaStats(dev, args.device)
    try:
        if "t2" in args.tests:
            err = run_t2(report, ctx, dev, gls, stats, args, sizes, duration)
            if err:
                errors.append(err)
        if "t3" in args.tests:
            err = run_t3(report, ctx, gls, stats, args, sizes, duration)
            if err:
                errors.append(err)
    finally:
        gls.restore()

    print_footer(report, start, errors)
    return EXIT_MEASUREMENT_ERROR if errors else EXIT_OK


def main():
    args = parse_args()
    return run_main(run, args, Report({"setup": {}, "t2": None, "t3": None}))


if __name__ == "__main__":
    sys.exit(main())
