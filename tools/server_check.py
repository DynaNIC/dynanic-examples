#!/usr/bin/env python3
# server_check.py: Check that the server can handle the full DMA throughput of the card.
# Copyright (C) DynaNIC Semiconductors, Ltd. - All Rights Reserved
# SPDX-License-Identifier: BSD-3-Clause
# Author: Jan Privara <privara@dyna-nic.com>, December 2026
#
# Unauthorized copying of this file, via any medium is strictly prohibited.
# Proprietary and confidential, additional license terms may apply.

"""Server + card performance check.

Lists the server properties that limit the DMA throughput of the card and measures the
throughput the server achieves with an increasing number of DMA channels. The check does not
depend on the Ethernet ports of the card (no transceivers are needed): the GLS (Gen Loop Switch)
modules in the firmware generate the RX traffic and drop the TX traffic.

Tests:
    T0  Inventory and static checks (card, PCIe, NUMA, CPU, memory, OS / driver).
    T1  Host micro-benchmarks (memory bandwidth, CPU frequency under load).
    T2  RX DMA: GLS generator -> RX DMA -> ndp-read (one reader per channel and core).
    T3  TX DMA: ndp-generate (one generator per channel and core) -> TX DMA -> GLS black hole.

The DMA tests use one physical core per DMA channel on the NUMA node of the card and go up to
the number of usable local cores. Results are printed and stored in a JSON report.

Requirements: root, python package `nfb`, tools ndp-read, ndp-generate and taskset.
Optional tools for T0: nfb-info, nfb-eth, nfb-dma, lspci, dmidecode, tuned-adm, systemctl.

Exit codes: 0 = the check completed, 1 = a measurement failed, 2 = a precondition failed,
130 = interrupted.

Example:
    sudo python3 server_check.py -d /dev/nfb0
    sudo python3 server_check.py -d /dev/nfb0 --mode full
"""

import argparse
import ctypes
import datetime
import json
import math
import multiprocessing as mp
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

VERSION = "1.0.0"

GLS_COMPATIBLE = "cesnet,ofm,gen_loop_switch"  # Device Tree compatible of the GLS modules
GLS_CLK_FREQ = 200_000_000  # [Hz] fixed assumption, stated in the report header
CRC_LEN = 4                 # [B] the generators send frames without CRC, it is added by the MAC
ETH_L1_OVERHEAD = 20        # [B] preamble + SFD + IPG
SM_CYCLES = 3               # speed meter measurements averaged per point

QUICK_SIZES = [64, 128, 256, 512, 1518]
FULL_SIZES = list(range(64, 1518, 128)) + [1518]
MODE_DEFAULTS = {
    "quick": {"sizes": QUICK_SIZES, "duration": 3.0},
    "full": {"sizes": FULL_SIZES, "duration": 5.0},
}

EXIT_OK = 0
EXIT_MEASUREMENT_ERROR = 1
EXIT_PRECONDITION = 2
EXIT_INTERRUPTED = 130

WIDTH = 80
GIB = 1024 ** 3
MIB = 1024 ** 2

PCI_ADDR_RE = re.compile(r"\b([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7])\b")
PCI_ADDR_FULL_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
PCIE_GEN = {2.5: 1, 5.0: 2, 8.0: 3, 16.0: 4, 32.0: 5, 64.0: 6}
SHALLOW_CSTATES = {"POLL", "C1", "C1E"}


class PreconditionError(Exception):
    """The check cannot run on this system (missing tool, no GLS, not root, ...)."""


class MeasurementError(Exception):
    """A measurement could not be completed (a tool failed, counters unavailable, ...)."""


class Terminated(Exception):
    """SIGTERM received."""


# ==============================================================================
# Generic helpers
# ==============================================================================

def read_sysfs(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def run_cmd(cmd, timeout=15, allow_fail=False):
    """Run a command and return its stdout; None if the tool is missing or fails."""
    if shutil.which(cmd[0]) is None:
        return None
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 and not allow_fail:
        return None
    return res.stdout


def parse_cpulist(text):
    """'0-3,8,10-11' -> [0, 1, 2, 3, 8, 10, 11]"""
    cpus = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            cpus.extend(range(int(lo), int(hi) + 1))
        else:
            cpus.append(int(part))
    return cpus


def fmt_cpulist(cpus):
    """[0, 1, 2, 3, 8] -> '0-3,8'"""
    cpus = sorted(set(cpus))
    parts = []
    i = 0
    while i < len(cpus):
        j = i
        while j + 1 < len(cpus) and cpus[j + 1] == cpus[j] + 1:
            j += 1
        parts.append(str(cpus[i]) if i == j else f"{cpus[i]}-{cpus[j]}")
        i = j + 1
    return ",".join(parts)


def parse_int_list(text):
    return [int(x) for x in text.split(",") if x.strip()]


def khz_to_ghz(khz):
    return None if khz is None else khz / 1e6


def fmt_ghz(val):
    return "?" if val is None else f"{val:.1f}"


def fmt_duration(seconds):
    m, s = divmod(int(round(seconds)), 60)
    return f"{m} min {s} s" if m else f"{s} s"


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


# ==============================================================================
# Console output and JSON report
# ==============================================================================

_progress_active = False


def progress(msg):
    """Single updating status line, only on an interactive terminal."""
    global _progress_active
    if sys.stdout.isatty():
        sys.stdout.write("\r\033[K" + msg)
        sys.stdout.flush()
        _progress_active = True


def clear_progress():
    global _progress_active
    if _progress_active:
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
        _progress_active = False


class Report:
    def __init__(self):
        self.data = {"meta": {}, "t0": {}, "t1": {}, "t2": None, "t3": None, "errors": []}
        self.marks = 0
        self._t0_items = None

    @staticmethod
    def line(text=""):
        clear_progress()
        print(text, flush=True)

    def banner(self, left, right=""):
        self.line("=" * WIDTH)
        self.line(f"{left}{right:>{WIDTH - len(left)}}" if right else left)
        self.line("=" * WIDTH)

    def test_header(self, name, title):
        self.line()
        self.line("-" * WIDTH)
        self.line(f" {name}  {title}")
        self.line("-" * WIDTH)

    def error(self, msg):
        self.data["errors"].append(msg)
        self.line(f" ERROR: {msg}")

    # T0 style rows: label, found value, expected value; '!' marks a difference
    def t0_section(self, title, columns=False):
        self._t0_items = self.data["t0"].setdefault(title, [])
        self.line()
        self.line(f" {title:<33} {'Found':<16} Expected" if columns else f" {title}")

    def row(self, label, found, expected=None, ok=None, note=None, cont=(), record=True):
        found_s = "n/a" if found is None else str(found)
        differs = ok is False
        if differs:
            self.marks += 1
        mark = "!" if differs else " "
        tail = "" if expected is None else str(expected)
        if note:
            tail += ("  " if tail else "") + f"({note})"
        if tail:
            self.line(f" {mark} {label:<31} {found_s:<16} {tail}")
        else:
            self.line(f" {mark} {label:<31} {found_s}")
        for c in cont:
            self.line(f"   {'':<31} {c}")
        if record and self._t0_items is not None:
            self._t0_items.append({
                "item": label, "found": found, "expected": expected,
                "differs": differs, "note": note, "details": list(cont),
            })

    def write_json(self, path):
        with open(path, "w") as f:
            json.dump(self.data, f, indent=2, default=str)


# ==============================================================================
# T0 data gathering
# ==============================================================================

def fdt_prop(node, name):
    try:
        return str(node.get_property(name).value)
    except Exception:
        return None


def fdt_compatibles(dev):
    """List of (node path, [compatible strings]) of the whole Device Tree."""
    found = []
    try:
        for path, _nodes, props in dev.fdt.walk():
            for p in props:
                if p.name != "compatible":
                    continue
                vals = getattr(p, "data", None)
                if not isinstance(vals, (list, tuple)):
                    vals = [getattr(p, "value", "")]
                found.append((path, [str(v) for v in vals]))
    except Exception:
        pass
    return found


def gls_nodes(dev, compats):
    names = [os.path.basename(path.rstrip("/")) for path, vals in compats
             if GLS_COMPATIBLE in vals]
    if names or compats:
        return names
    # Fallback (Device Tree walk not available): the same lookup as gls_mod.py
    try:
        bar = dev.fdt.get_node("firmware").get_subnode("mi_pci0_bar0")
        return [n.name for n in bar.nodes if re.match(r"^dbg_gls\d+$", n.name)]
    except Exception:
        return []


def dma_type(compats):
    flat = [c for _path, vals in compats for c in vals]
    if any("dma_ctrl_calypte" in c for c in flat):
        return "Calypte"
    if any(re.match(r"netcope,dma_ctrl_(ndp|sze)", c) for c in flat):
        return "Medusa"
    return "unknown DMA"


def card_pci_addrs(device):
    out = run_cmd(["nfb-info", "-d", device, "-q", "pci"]) or ""
    addrs = [a.lower() for a in PCI_ADDR_RE.findall(out)]
    if not addrs:
        link = os.path.realpath(f"/sys/class/nfb/{os.path.basename(device)}/device")
        found = PCI_ADDR_RE.findall(link)
        if found:
            addrs = [found[-1].lower()]
    return list(dict.fromkeys(addrs))


def parse_kv_output(text):
    """'Key : value' lines -> {key.lower(): value} (first occurrence wins)."""
    res = {}
    for line in (text or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            res.setdefault(k.strip().lower(), v.strip())
    return res


def kv_get(info, *needles):
    for needle in needles:
        for k, v in info.items():
            if needle in k and v:
                return v
    return None


def eth_speeds(device):
    """Speeds [Gbps] of the Ethernet ports as reported by nfb-eth (empty list if unknown)."""
    for cmd in (["nfb-eth", "-d", device], ["nfb-eth", "-d", device, "-P"]):
        out = run_cmd(cmd) or ""
        speeds = []
        for val, unit in re.findall(r"^\s*(?:PMA\s+)?speed\s*:\s*([\d.]+)\s*([GM])", out, re.M | re.I):
            speeds.append(float(val) / (1000.0 if unit.upper() == "M" else 1.0))
        if speeds:
            return speeds
    return []


def pcie_link_info(addr):
    out = run_cmd(["lspci", "-vvv", "-s", addr])
    if not out:
        return None
    info = {}
    m = re.search(r"LnkCap:.*?Speed ([\d.]+)GT/s,\s*Width x(\d+)", out)
    if m:
        info["cap"] = (float(m.group(1)), int(m.group(2)))
    m = re.search(r"LnkSta:\s*Speed ([\d.]+)GT/s[^,]*,\s*Width x(\d+)", out)
    if m:
        info["sta"] = (float(m.group(1)), int(m.group(2)))
    m = re.search(r"MaxPayload (\d+) bytes, MaxReadReq (\d+) bytes", out)
    if m:
        info["mps"], info["mrrs"] = int(m.group(1)), int(m.group(2))
    m = re.search(r"DevCtl:(.*?)DevSta:", out, re.S)
    if m:
        t = re.search(r"ExtTag([+-])", m.group(1))
        if t:
            info["ext_tag"] = t.group(1) == "+"
    m = re.search(r"DevCtl2:(.*?)(?:DevSta2:|LnkCap2:|LnkCtl2:)", out, re.S)
    if m:
        t = re.search(r"10BitTagReq([+-])", m.group(1))
        if t:
            info["tag10"] = t.group(1) == "+"
    m = re.search(r"LnkCtl:\s*ASPM ([^;]+);", out)
    if m:
        info["aspm"] = m.group(1).strip()
    return info


def fmt_link(link):
    if not link:
        return None
    speed, width = link
    gen = PCIE_GEN.get(speed)
    return f"{'Gen' + str(gen) if gen else f'{speed:g}GT/s'} x{width}"


def aer_counts(addr):
    base = f"/sys/bus/pci/devices/{addr}"

    def total(fname, key):
        txt = read_sysfs(f"{base}/{fname}")
        if txt is None:
            return None
        m = re.search(rf"{key}\s+(\d+)", txt)
        return int(m.group(1)) if m else None

    cor = total("aer_dev_correctable", "TOTAL_ERR_COR")
    nonfatal = total("aer_dev_nonfatal", "TOTAL_ERR_NONFATAL")
    fatal = total("aer_dev_fatal", "TOTAL_ERR_FATAL")
    if cor is None and nonfatal is None and fatal is None:
        return None
    return (cor or 0, (nonfatal or 0) + (fatal or 0))


def pci_topology(addr):
    """(sysfs path, list of upstream bridges from the root port down)"""
    path = os.path.realpath(f"/sys/bus/pci/devices/{addr}")
    comps = [c for c in path.split("/") if PCI_ADDR_FULL_RE.fullmatch(c)]
    return path, comps[:-1]


def devices_under_root_port(addr, card_addrs):
    """Other (non-bridge) PCI devices sharing the root port with the card."""
    path, bridges = pci_topology(addr)
    if not bridges:
        return []
    root = bridges[0]
    root_path = path[:path.index(root) + len(root)]
    card_slots = {a.rsplit(".", 1)[0] for a in card_addrs}
    others = []
    for _dirpath, dirnames, _files in os.walk(root_path):
        for d in dirnames:
            if not PCI_ADDR_FULL_RE.fullmatch(d) or d in bridges or d.rsplit(".", 1)[0] in card_slots:
                continue
            if (read_sysfs(f"/sys/bus/pci/devices/{d}/class") or "").startswith("0x0604"):
                continue
            others.append(d)
    return sorted(set(others))


def numa_nodes():
    """{node: [cpus]}; a single node 0 with all online CPUs if NUMA info is not available."""
    nodes = {}
    base = "/sys/devices/system/node"
    try:
        for d in os.listdir(base):
            m = re.fullmatch(r"node(\d+)", d)
            if m:
                nodes[int(m.group(1))] = parse_cpulist(read_sysfs(f"{base}/{d}/cpulist"))
    except OSError:
        pass
    if not nodes:
        nodes[0] = parse_cpulist(read_sysfs("/sys/devices/system/cpu/online"))
    return dict(sorted(nodes.items()))


def node_meminfo(node, key):
    """Value of a /sys/devices/system/node/nodeN/meminfo key in bytes (None if unknown)."""
    txt = read_sysfs(f"/sys/devices/system/node/node{node}/meminfo") or ""
    m = re.search(rf"{key}:\s*(\d+)\s*kB", txt)
    return int(m.group(1)) * 1024 if m else None


def cpu_topology():
    """(online cpus, physical cores as sorted tuples of sibling cpus, set of package ids)"""
    online = parse_cpulist(read_sysfs("/sys/devices/system/cpu/online"))
    cores = set()
    packages = set()
    for c in online:
        topo = f"/sys/devices/system/cpu/cpu{c}/topology"
        sib = read_sysfs(f"{topo}/core_cpus_list") or read_sysfs(f"{topo}/thread_siblings_list") or str(c)
        cores.add(tuple(sorted(parse_cpulist(sib))))
        packages.add(read_sysfs(f"{topo}/physical_package_id", "0"))
    return online, sorted(cores), packages


def cpu_model():
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def deepest_cstate(cpu):
    base = f"/sys/devices/system/cpu/cpu{cpu}/cpuidle"
    try:
        states = sorted((int(d[5:]), d) for d in os.listdir(base) if re.fullmatch(r"state\d+", d))
    except OSError:
        return None
    deepest = None
    for _idx, d in states:
        if read_sysfs(f"{base}/{d}/disable", "0") == "0":
            deepest = read_sysfs(f"{base}/{d}/name")
    return deepest


def turbo_state():
    no_turbo = read_sysfs("/sys/devices/system/cpu/intel_pstate/no_turbo")
    if no_turbo is not None:
        return "off" if no_turbo == "1" else "on"
    boost = read_sysfs("/sys/devices/system/cpu/cpufreq/boost")
    if boost is not None:
        return "on" if boost == "1" else "off"
    return None


def dimm_info():
    out = run_cmd(["dmidecode", "-t", "17"])
    if out is None:
        return None
    dimms = []
    for block in out.split("\n\n"):
        if "Memory Device" not in block:
            continue
        fields = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                fields.setdefault(k.strip(), v.strip())
        size = fields.get("Size", "")
        dimms.append({
            "installed": bool(re.match(r"\d", size)),
            "size": size,
            "speed": fields.get("Speed", ""),
            "configured": fields.get("Configured Memory Speed") or fields.get("Configured Clock Speed") or "",
        })
    return dimms


def mt_value(text):
    m = re.match(r"(\d+)", text or "")
    return int(m.group(1)) if m else None


def iommu_mode(addr):
    group = f"/sys/bus/pci/devices/{addr}/iommu_group"
    if not os.path.exists(group):
        return "off"
    gtype = read_sysfs(f"{group}/type")
    if gtype == "identity":
        return "passthrough"
    return f"translated ({gtype})" if gtype else "on (type unknown)"


def tuned_profile():
    out = run_cmd(["tuned-adm", "active"])
    if out:
        m = re.search(r"Current active profile:\s*(\S+)", out)
        if m:
            return m.group(1)
    return read_sysfs("/etc/tuned/active_profile") or None


def service_state(name):
    out = run_cmd(["systemctl", "is-active", name], allow_fail=True)
    return out.strip() if out else None


def required_rates(line_rate_gbps, size):
    """Packet rate [Mpps] of the Ethernet line rate for a frame size (incl. CRC)."""
    return line_rate_gbps * 1e3 / ((size + ETH_L1_OVERHEAD) * 8)


# ==============================================================================
# T0: Inventory and static checks
# ==============================================================================

def run_t0(report, dev, args, pci_addrs):
    report.test_header("T0", "Inventory and static checks")
    ctx = {"pci": pci_addrs}

    # --- Card / firmware ------------------------------------------------------
    compats = fdt_compatibles(dev)
    try:
        fw = dev.fdt.get_node("firmware")
    except Exception:
        fw = None
    info = parse_kv_output(run_cmd(["nfb-info", "-d", args.device]))
    card = (fdt_prop(fw, "card-name") if fw else None) or kv_get(info, "card name", "board name")
    project = " ".join(x for x in (
        fdt_prop(fw, "project-name") if fw else None,
        fdt_prop(fw, "project-variant") if fw else None,
        fdt_prop(fw, "project-version") if fw else None,
    ) if x) or kv_get(info, "project name", "design name")
    build = kv_get(info, "built at", "build time", "build date")

    try:
        n_eth = len(list(dev.eth))
    except Exception:
        n_eth = None
    speeds = eth_speeds(args.device)
    line_rate = None
    if args.line_rate:
        line_rate = args.line_rate
    elif speeds and n_eth:
        line_rate = sum(speeds) if len(speeds) == n_eth else n_eth * max(speeds)

    rx_q = len(dev.ndp.rx)
    tx_q = len(dev.ndp.tx)
    gls = gls_nodes(dev, compats)
    ctx.update(card=card, rx_queues=rx_q, tx_queues=tx_q, gls_count=len(gls), line_rate=line_rate,
               dma=dma_type(compats))

    report.t0_section("Card / firmware")
    report.row("Card", card)
    report.row("Firmware", f"{project} (built {build})" if project and build else (project or build))
    if n_eth is None:
        eth_text = None
    elif speeds and len(set(speeds)) == 1:
        eth_text = f"{n_eth} x {speeds[0]:g}G (from nfb-eth)"
    elif speeds:
        eth_text = f"{n_eth} ports: " + ", ".join(f"{s:g}G" for s in speeds)
    else:
        eth_text = f"{n_eth} ports, speed unknown"
    report.row("Ethernet ports", eth_text)
    report.row("DMA", f"{ctx['dma']}, RX {rx_q} / TX {tx_q} queues, "
                      f"{len(pci_addrs)} PCIe endpoint{'s' if len(pci_addrs) != 1 else ''}")
    report.row("GLS modules", f"{len(gls)} ({', '.join(gls)})" if gls else "0")

    # --- PCIe -----------------------------------------------------------------
    for addr in pci_addrs:
        report.t0_section(f"PCIe {addr}", columns=True)
        link = pcie_link_info(addr)
        if link is None:
            report.row("lspci", "not available (install pciutils)")
            continue
        cap, sta = link.get("cap"), link.get("sta")
        report.row("Link speed / width", fmt_link(sta), fmt_link(cap), ok=(sta == cap) if cap and sta else None,
                   note="LnkCap")
        _path, bridges = pci_topology(addr)
        if bridges:
            up = bridges[-1]
            up_link = pcie_link_info(up) or {}
            up_cap, up_sta = up_link.get("cap"), up_link.get("sta")
            exp = (min(up_cap[0], cap[0]), min(up_cap[1], cap[1])) if up_cap and cap else None
            report.row(f"Upstream {up}", fmt_link(up_sta), fmt_link(exp),
                       ok=(up_sta == exp) if up_sta and exp else None)
        if "mps" in link:
            report.row("MaxPayload / MaxReadReq", f"{link['mps']} / {link['mrrs']} B")
        if "ext_tag" in link or "tag10" in link:
            onoff = {True: "on", False: "off", None: "?"}
            report.row("Extended tags / 10-bit tags",
                       f"{onoff[link.get('ext_tag')]} / {onoff[link.get('tag10')]}")
        if "aspm" in link:
            aspm = link["aspm"].lower()
            report.row("ASPM", aspm, "disabled", ok=aspm == "disabled")
        aer = aer_counts(addr)
        report.row("AER corrected / uncorrected", f"{aer[0]} / {aer[1]}" if aer else None,
                   "0 / 0" if aer else None, ok=(aer == (0, 0)) if aer else None)
        others = devices_under_root_port(addr, pci_addrs)
        if others:
            names = []
            for o in others[:5]:
                desc = (run_cmd(["lspci", "-s", o]) or o).strip()
                names.append(desc)
            report.row("Other devices on root port", f"{len(others)}", "none", ok=False, cont=names)
        else:
            report.row("Other devices on root port", "none")

    # --- NUMA -----------------------------------------------------------------
    nodes = numa_nodes()
    report.t0_section("NUMA")
    card_node = None
    for addr in pci_addrs:
        n = read_sysfs(f"/sys/bus/pci/devices/{addr}/numa_node")
        n = int(n) if n is not None and re.fullmatch(r"-?\d+", n) else None
        label = "Card NUMA node" if len(pci_addrs) == 1 else f"NUMA node {addr}"
        if n is not None and n < 0 and len(nodes) > 1:
            report.row(label, f"{n} (unknown)", "0.." + str(max(nodes)), ok=False,
                       note="check BIOS NUMA / SNC / NPS settings")
        else:
            report.row(label, n)
        if card_node is None and n is not None and n >= 0:
            card_node = n
    if card_node is None or card_node not in nodes:
        card_node = min(nodes)
    node_lines = []
    for n, cpus in nodes.items():
        mem = node_meminfo(n, "MemTotal")
        node_lines.append(f"node {n}: CPUs {fmt_cpulist(cpus)}" + (f", {mem / GIB:.0f} GiB" if mem else ""))
    report.row("Nodes", str(len(nodes)), cont=node_lines)

    # --- CPU ------------------------------------------------------------------
    online, phys_cores, packages = cpu_topology()
    cpu_node = {c: n for n, cpus in nodes.items() for c in cpus}
    local = [core for core in phys_cores if cpu_node.get(core[0]) == card_node]
    cpu0_excluded = any(0 in core for core in local)
    usable = sorted(core[0] for core in local if 0 not in core)
    ctx.update(node=card_node, cores=usable)

    report.t0_section("CPU", columns=True)
    report.row("Model", f"{cpu_model()}, {len(packages)} socket{'s' if len(packages) != 1 else ''}")
    report.row("Physical cores / threads", f"{len(phys_cores)} / {len(online)}")
    smt = read_sysfs("/sys/devices/system/cpu/smt/active")
    smt = ("on" if smt == "1" else "off") if smt is not None else ("on" if len(online) > len(phys_cores) else "off")
    report.row("SMT", smt, note="siblings are not used by the tests" if smt == "on" else None)
    check_cpus = usable or online[:1]
    governors = {read_sysfs(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_governor") for c in check_cpus}
    governors.discard(None)
    if governors:
        report.row("Frequency governor", ",".join(sorted(governors)), "performance",
                   ok=governors == {"performance"})
    else:
        report.row("Frequency governor", "n/a (no cpufreq)")
    c = check_cpus[0] if check_cpus else 0
    driver = read_sysfs(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_driver")
    if driver:
        report.row("Frequency driver", driver)
    base = read_sysfs(f"/sys/devices/system/cpu/cpu{c}/cpufreq/base_frequency")
    fmax = read_sysfs(f"/sys/devices/system/cpu/cpu{c}/cpufreq/cpuinfo_max_freq")
    base_ghz = khz_to_ghz(int(base)) if base and base.isdigit() else None
    max_ghz = khz_to_ghz(int(fmax)) if fmax and fmax.isdigit() else None
    ctx.update(base_ghz=base_ghz, max_ghz=max_ghz)
    if base_ghz or max_ghz:
        report.row("Base / max turbo", f"{fmt_ghz(base_ghz)} / {fmt_ghz(max_ghz)} GHz")
    turbo = turbo_state()
    if turbo:
        report.row("Turbo", turbo, "on", ok=turbo == "on")
    cstate = deepest_cstate(c)
    if cstate:
        report.row("Deepest enabled C-state", cstate, "C1", ok=cstate.upper() in SHALLOW_CSTATES)
    else:
        report.row("Deepest enabled C-state", "n/a (no cpuidle)")
    isolated = read_sysfs("/sys/devices/system/cpu/isolated") or ""
    nohz = read_sysfs("/sys/devices/system/cpu/nohz_full") or ""
    nohz = "" if nohz == "(null)" else nohz
    report.row("isolcpus / nohz_full", f"{isolated or 'none'} / {nohz or 'none'}")

    # --- Memory ---------------------------------------------------------------
    report.t0_section("Memory", columns=True)
    totals = [node_meminfo(n, "MemTotal") for n in nodes]
    if all(t is not None for t in totals):
        label = "Total (" + " / ".join(f"node {n}" for n in nodes) + ")"
        report.row(label if len(label) <= 31 else "Total per node",
                   " / ".join(f"{t / GIB:.0f}" for t in totals) + " GiB")
    dimms = dimm_info()
    if dimms is None:
        report.row("DIMMs", "n/a (dmidecode not available)")
    elif dimms:
        installed = [d for d in dimms if d["installed"]]
        sockets = max(1, len(packages))
        ok = len(installed) * 2 >= len(dimms) and len(installed) % sockets == 0
        report.row("Populated DIMM slots", f"{len(installed)} of {len(dimms)}",
                   f">= {math.ceil(len(dimms) / 2)}, same per socket", ok=ok)
        sizes = {}
        for d in installed:
            sizes[d["size"]] = sizes.get(d["size"], 0) + 1
        if sizes:
            report.row("DIMM sizes", ", ".join(f"{n} x {s}" for s, n in sizes.items()), "identical",
                       ok=len(sizes) == 1)
        conf = sorted({mt_value(d["configured"]) for d in installed} - {None})
        rated = sorted({mt_value(d["speed"]) for d in installed} - {None})
        if conf or rated:
            slower = bool(conf and rated and max(conf) < min(rated))
            report.row("Configured / rated speed",
                       f"{','.join(map(str, conf)) or '?'} / {','.join(map(str, rated)) or '?'} MT/s",
                       note="below rated: CPU limit or DIMM population" if slower else None)

    # --- OS / driver ----------------------------------------------------------
    report.t0_section("OS / driver", columns=True)
    report.row("Kernel", platform.release())
    nfb_ver = read_sysfs("/sys/module/nfb/version") or (run_cmd(["modinfo", "-F", "version", "nfb"]) or "").strip()
    report.row("nfb driver", nfb_ver or None)
    params = []
    pdir = "/sys/module/nfb/parameters"
    try:
        for p in sorted(os.listdir(pdir)):
            if re.search(r"buf|ring|size|ndp", p, re.I):
                params.append(f"{p}={read_sysfs(os.path.join(pdir, p), '?')}")
    except OSError:
        pass
    if params:
        report.row("nfb module params", params[0], cont=params[1:])
    if pci_addrs:
        mode = iommu_mode(pci_addrs[0])
        report.row("IOMMU", mode, "off / passthrough", ok=mode in ("off", "passthrough"))
    report.row("irqbalance", service_state("irqbalance"))
    report.row("tuned profile", tuned_profile())

    # --- Summary --------------------------------------------------------------
    report.t0_section("Summary")
    groups = max(1, len(gls))
    cap_rx = min(rx_q, len(usable), (rx_q // groups) * groups)
    cap_tx = min(tx_q, len(usable), (tx_q // groups) * groups)
    ctx.update(cap_rx=cap_rx, cap_tx=cap_tx)
    queues_needed = max(rx_q, tx_q)
    caps = f"T2/T3 cap = {cap_rx}" if cap_rx == cap_tx else f"T2 cap = {cap_rx}, T3 cap = {cap_tx}"
    report.row("DMA queues vs local cores",
               f"{rx_q} RX / {tx_q} TX queues, {len(usable)} usable physical cores",
               ok=len(usable) >= queues_needed,
               cont=[f"on node {card_node}" + (" (core 0 excluded)" if cpu0_excluded else "") + f" -> {caps}"])
    if line_rate:
        report.row("Card line rate", f"{line_rate:g} Gbps  (64B: {required_rates(line_rate, 64):.1f} Mpps, "
                                     f"1518B: {required_rates(line_rate, 1518):.1f} Mpps)")
        report.row("Required DMA bandwidth", f"{line_rate / 8:.1f} GB/s per direction")
    else:
        report.row("Card line rate", "unknown (use --line-rate)")
    return ctx


# ==============================================================================
# T1: Host micro-benchmarks
# ==============================================================================

def _mem_worker(cpu, size, duration, barrier, queue):
    try:
        os.sched_setaffinity(0, {cpu})
        libc = ctypes.CDLL(None)
        memchr = libc.memchr
        memchr.restype = ctypes.c_void_p
        memchr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
        # Allocated and touched by the pinned process: first-touch places the pages on the local node
        src = ctypes.create_string_buffer(size)
        dst = ctypes.create_string_buffer(size)
        ctypes.memset(src, 0, size)
        ctypes.memset(dst, 0, size)
        a_src, a_dst = ctypes.addressof(src), ctypes.addressof(dst)
        res = {}
        for phase in ("read", "write", "copy"):
            barrier.wait(timeout=120)
            moved = 0
            t0 = time.perf_counter()
            while True:
                if phase == "read":
                    memchr(a_src, 1, size)  # scans the whole buffer, the byte is never found
                    moved += size
                elif phase == "write":
                    ctypes.memset(a_dst, 0x5A, size)
                    moved += size
                else:
                    ctypes.memmove(a_dst, a_src, size)
                    moved += 2 * size  # read + write
                elapsed = time.perf_counter() - t0
                if elapsed >= duration:
                    break
            res[phase] = (moved, elapsed)
        queue.put((cpu, res))
    except Exception as e:
        try:
            barrier.abort()
        except Exception:
            pass
        queue.put((cpu, {"error": str(e)}))


def _spin_worker(cpu, duration):
    os.sched_setaffinity(0, {cpu})
    end = time.monotonic() + duration
    while time.monotonic() < end:
        pass


def cur_freq_ghz(cpus):
    vals = {}
    for c in cpus:
        f = read_sysfs(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_cur_freq")
        if f and f.isdigit():
            vals[c] = int(f) / 1e6
    if len(vals) == len(cpus):
        return list(vals.values())
    # Fallback: /proc/cpuinfo
    try:
        with open("/proc/cpuinfo") as f:
            txt = f.read()
        for block in txt.split("\n\n"):
            p = re.search(r"^processor\s*:\s*(\d+)", block, re.M)
            m = re.search(r"^cpu MHz\s*:\s*([\d.]+)", block, re.M)
            if p and m and int(p.group(1)) in cpus:
                vals[int(p.group(1))] = float(m.group(1)) / 1e3
    except OSError:
        pass
    return list(vals.values())


def run_t1(report, ctx):
    cores = ctx["cores"]
    node = ctx["node"]
    report.test_header("T1", f"Host micro-benchmarks (node {node}, {len(cores)} cores)")
    t1 = report.data["t1"]
    t1.update(node=node, cores=cores)
    if not cores:
        report.error("T1 skipped: no usable cores on the card's NUMA node")
        return

    mpc = mp.get_context("fork")

    # --- Memory bandwidth -----------------------------------------------------
    free = node_meminfo(node, "MemFree")
    size = 128 * MIB
    if free:
        size = min(size, int(free * 0.25 / (2 * len(cores))))
    size -= size % 4096
    if size < 16 * MIB:
        report.row("Memory bandwidth", "skipped (not enough free memory on the node)", record=False)
    else:
        progress("T1: memory bandwidth ...")
        barrier = mpc.Barrier(len(cores))
        queue = mpc.Queue()
        procs = [mpc.Process(target=_mem_worker, args=(c, size, 1.5, barrier, queue), daemon=True) for c in cores]
        for p in procs:
            p.start()
        results = []
        try:
            for _ in procs:
                results.append(queue.get(timeout=180))
        finally:
            for p in procs:
                p.join(timeout=5)
                if p.is_alive():
                    p.terminate()
        errors = [r["error"] for _c, r in results if "error" in r]
        if errors:
            report.error(f"T1 memory benchmark failed: {errors[0]}")
        else:
            for i, phase in enumerate(("read", "write", "copy")):
                moved = sum(r[phase][0] for _c, r in results)
                elapsed = max(r[phase][1] for _c, r in results)
                gbs = moved / elapsed / 1e9
                t1[f"mem_{phase}_gbs"] = round(gbs, 2)
                label = f"Memory bandwidth  {phase}" if i == 0 else f"                  {phase}"
                report.row(label, f"{gbs:.1f} GB/s", note="read + write bytes" if phase == "copy" else None,
                           record=False)
            t1["mem_buffer_mib_per_core"] = size // MIB

    # --- CPU frequency under load ---------------------------------------------
    progress("T1: CPU frequency under load ...")
    procs = [mpc.Process(target=_spin_worker, args=(c, 3.0), daemon=True) for c in cores]
    for p in procs:
        p.start()
    samples = []
    try:
        time.sleep(1.0)
        for _ in range(6):
            samples.extend(cur_freq_ghz(cores))
            time.sleep(0.25)
    finally:
        for p in procs:
            p.join(timeout=5)
            if p.is_alive():
                p.terminate()
    if samples:
        avg, mn = sum(samples) / len(samples), min(samples)
        t1.update(freq_avg_ghz=round(avg, 3), freq_min_ghz=round(mn, 3))
        report.row("CPU freq under load  avg / min", f"{avg:.2f} / {mn:.2f} GHz",
                   note=f"base {fmt_ghz(ctx.get('base_ghz'))}, max turbo {fmt_ghz(ctx.get('max_ghz'))}",
                   record=False)
    else:
        report.row("CPU freq under load", "n/a (frequency not readable)", record=False)


# ==============================================================================
# T2 / T3: DMA throughput
# ==============================================================================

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
    print_table(report, "Throughput [Gbps]", points, counts, sizes, "gbps", "{:.2f}")
    offered = None
    if gls.has_sm and counts:
        offered = {s: points[(counts[-1], s)].get("offered_mpps") for s in sizes if (counts[-1], s) in points}
    print_table(report, "Packet rate [Mpps]", points, counts, sizes, "mpps", "{:.1f}", extra=offered)
    print_table(report, "Discarded in DMA [% of received + discarded]", points, counts, sizes,
                "discard_pct", "{:.1f}")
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
    print_table(report, "Packet rate [Mpps]", points, counts, sizes, "mpps", "{:.1f}")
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
        prog="server_check.py",
        description="Check that the server can handle the full DMA throughput of the card "
                    "(no transceivers needed, uses the GLS modules of the firmware).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes: 0 completed, 1 measurement failed, 2 precondition failed, 130 interrupted.",
    )
    parser.add_argument("-d", "--device", default="/dev/nfb0", help="NFB device (default: /dev/nfb0)")
    parser.add_argument("-m", "--mode", choices=MODE_DEFAULTS.keys(), default="quick",
                        help="quick: 5 frame sizes, 3 s per point; full: 64-1518 B sweep, 5 s per point "
                             "(default: quick)")
    parser.add_argument("-t", "--duration", type=float, help="measurement time per point [s] (overrides mode)")
    parser.add_argument("-s", "--sizes", type=parse_int_list,
                        help="frame sizes incl. CRC, e.g. 64,512,1518 (overrides mode)")
    parser.add_argument("-c", "--channels", type=parse_int_list,
                        help="channel counts to test, e.g. 1,4,8 (default: 1,2,4,... up to the cap)")
    parser.add_argument("--tests", default="t1,t2,t3",
                        help="tests to run besides T0, comma separated (default: t1,t2,t3)")
    parser.add_argument("--line-rate", type=float, help="aggregate Ethernet line rate of the card [Gbps] "
                                                         "(default: from nfb-eth)")
    parser.add_argument("--warmup", type=float, default=1.0, help="time before each measurement [s] (default: 1)")
    parser.add_argument("--ndp-read-args", default="", help="extra arguments for ndp-read, e.g. '-P'")
    parser.add_argument("--ndp-generate-args", default="", help="extra arguments for ndp-generate")
    parser.add_argument("-o", "--output", help="JSON report path (default: ./server_check_<host>_<time>.json)")
    args = parser.parse_args()

    if re.fullmatch(r"\d+", args.device):
        args.device = f"/dev/nfb{args.device}"
    args.tests = {t.strip().lower() for t in args.tests.split(",") if t.strip()}
    unknown = args.tests - {"t1", "t2", "t3"}
    if unknown:
        parser.error(f"unknown tests: {', '.join(sorted(unknown))}")
    if args.sizes and any(s < 64 or s > 1518 for s in args.sizes):
        parser.error("frame sizes must be within 64..1518 B")
    return args


def check_preconditions(args):
    if os.geteuid() != 0:
        raise PreconditionError("must be run as root")
    try:
        import nfb  # noqa: F401
    except ImportError as e:
        raise PreconditionError(f"python package 'nfb' not available ({e})")
    dma_tests = args.tests & {"t2", "t3"}
    needed = ["taskset"] if dma_tests else []
    needed += ["ndp-read"] if "t2" in args.tests else []
    needed += ["ndp-generate"] if "t3" in args.tests else []
    missing = [t for t in needed if shutil.which(t) is None]
    if missing:
        raise PreconditionError(f"missing tools: {', '.join(missing)}")
    if not os.path.exists(args.device):
        raise PreconditionError(f"device {args.device} does not exist")


def run(args, report, start):
    check_preconditions(args)
    import nfb

    mode = MODE_DEFAULTS[args.mode]
    sizes = args.sizes or mode["sizes"]
    duration = args.duration or mode["duration"]
    now = datetime.datetime.now()
    host = socket.gethostname().partition(".")[0]
    json_path = args.output or f"server_check_{host}_{now:%Y%m%d-%H%M}.json"
    report.data["meta"].update(
        script_version=VERSION, host=host, date=now.isoformat(timespec="seconds"), device=args.device,
        mode=args.mode, frame_sizes=sizes, duration_s=duration, warmup_s=args.warmup,
        gls_clock_hz=GLS_CLK_FREQ, rate_layer="L2 incl. CRC", tests=sorted(args.tests),
        ndp_read_args=args.ndp_read_args, ndp_generate_args=args.ndp_generate_args,
    )
    report.json_path = json_path

    try:
        dev = nfb.open(args.device)
    except Exception as e:
        raise PreconditionError(f"cannot open {args.device}: {e}")
    pci = card_pci_addrs(args.device)
    report.data["meta"]["pci"] = pci

    report.banner(" Server + card performance check", f"mode: {args.mode}")
    report.line(f" {'Host':<12}: {host:<24} {'Date':<7}: {now:%Y-%m-%d %H:%M:%S}")
    dev_text = f"{args.device} ({', '.join(pci)})" if pci else args.device
    report.line(f" {'Device':<12}: {dev_text:<24} {'Script':<7}: {VERSION}")
    report.line(f" {'Assumptions':<12}: GLS clock {GLS_CLK_FREQ / 1e6:g} MHz, {duration:g} s per measurement point,")
    report.line(f" {'':<12}  rates at L2 incl. CRC, frame sizes incl. CRC")

    ctx = run_t0(report, dev, args, pci)

    if "t1" in args.tests:
        run_t1(report, ctx)

    errors = []
    dma_tests = [t for t in ("t2", "t3") if t in args.tests]
    if dma_tests:
        if ctx["gls_count"] == 0:
            raise PreconditionError("no GLS module found in the firmware, T2/T3 cannot run")
        if not ctx["cores"]:
            raise PreconditionError(f"no usable physical cores on NUMA node {ctx['node']}")
        if "t2" in dma_tests and ctx["rx_queues"] == 0:
            raise PreconditionError("no RX DMA queues")
        if "t3" in dma_tests and ctx["tx_queues"] == 0:
            raise PreconditionError("no TX DMA queues")
        gls = GlsControl(dev, ctx["gls_count"])
        if not gls.has_sm:
            report.line(" NOTE: GLS speed meters not found, the offered rate is not reported")
        stats = DmaStats(dev, args.device)
        try:
            if "t2" in dma_tests:
                err = run_t2(report, ctx, dev, gls, stats, args, sizes, duration)
                if err:
                    errors.append(err)
            if "t3" in dma_tests:
                err = run_t3(report, ctx, gls, stats, args, sizes, duration)
                if err:
                    errors.append(err)
        finally:
            gls.restore()

    report.line()
    report.line("=" * WIDTH)
    report.line(f" Done in {fmt_duration(time.monotonic() - start)}. Report: {json_path}")
    if report.marks:
        report.line(f" Items marked '!' differ from the expected value (see T0): {report.marks}")
    if errors:
        report.line(f" Measurement errors: {len(errors)} (see above)")
    report.line("=" * WIDTH)
    return EXIT_MEASUREMENT_ERROR if errors else EXIT_OK


def _on_sigterm(_signum, _frame):
    raise Terminated()


def main():
    args = parse_args()
    signal.signal(signal.SIGTERM, _on_sigterm)
    report = Report()
    report.json_path = None
    start = time.monotonic()
    code = EXIT_OK
    try:
        code = run(args, report, start)
    except PreconditionError as e:
        clear_progress()
        print(f"ERROR: {e}", file=sys.stderr)
        report.data["errors"].append(str(e))
        code = EXIT_PRECONDITION
    except (KeyboardInterrupt, Terminated):
        clear_progress()
        print("\nInterrupted.", file=sys.stderr)
        report.data["meta"]["interrupted"] = True
        code = EXIT_INTERRUPTED
    except Exception as e:
        report.data["errors"].append(f"unexpected error: {e!r}")
        code = EXIT_MEASUREMENT_ERROR
        raise
    finally:
        clear_progress()
        report.data["meta"]["elapsed_s"] = round(time.monotonic() - start, 1)
        report.data["meta"]["exit_code"] = code
        if report.json_path:
            try:
                report.write_json(report.json_path)
            except OSError as e:
                print(f"ERROR: cannot write the report {report.json_path}: {e}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
