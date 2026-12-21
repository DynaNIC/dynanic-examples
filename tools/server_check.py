#!/usr/bin/env python3
# server_check.py: Check the server properties that limit the DMA throughput of the card.
# Copyright (C) DynaNIC Semiconductors, Ltd. - All Rights Reserved
# SPDX-License-Identifier: BSD-3-Clause
# Author: Jan Privara <privara@dyna-nic.com>, December 2026
#
# Unauthorized copying of this file, via any medium is strictly prohibited.
# Proprietary and confidential, additional license terms may apply.

"""Server + card check.

Lists the server properties that limit the DMA throughput of the card, marks the ones that
differ from the recommended values and runs a short host micro-benchmark. The DMA throughput
itself is measured by performance_test.py (T2 / T3), which reuses the helpers of this module.

Tests:
    T0  Inventory and static checks (card, PCIe, NUMA, CPU, memory, OS / driver).
    T1  Host micro-benchmarks (memory bandwidth, CPU frequency under load).

Results are printed and stored in a JSON report.

Requirements: root, python package `nfb`.
Optional tools for T0: nfb-info, nfb-eth, lspci, dmidecode, tuned-adm, systemctl.

Exit codes: 0 = the check completed, 1 = a measurement failed, 2 = a precondition failed,
130 = interrupted.

Example:
    sudo python3 server_check.py -d /dev/nfb0
    sudo python3 server_check.py -d /dev/nfb0 --no-bench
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
import shutil
import signal
import socket
import subprocess
import sys
import time

VERSION = "1.1.0"

GLS_COMPATIBLE = "cesnet,ofm,gen_loop_switch"  # Device Tree compatible of the GLS modules
ETH_L1_OVERHEAD = 20        # [B] preamble + SFD + IPG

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
    """Console output and the JSON report; `sections` are the top-level keys of the results."""

    def __init__(self, sections):
        self.data = {"meta": {}, **sections, "errors": []}
        self.marks = 0
        self.json_path = None
        self._items = None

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
    def t0_section(self, title, columns=False, store="t0"):
        self._items = self.data[store].setdefault(title, [])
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
        if record and self._items is not None:
            self._items.append({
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


def card_identity(dev, device):
    """(card name, firmware project, build time) from the Device Tree, falls back to nfb-info."""
    try:
        fw = dev.fdt.get_node("firmware")
    except Exception:
        fw = None
    info = parse_kv_output(run_cmd(["nfb-info", "-d", device]))
    card = (fdt_prop(fw, "card-name") if fw else None) or kv_get(info, "card name", "board name")
    project = " ".join(x for x in (
        fdt_prop(fw, "project-name") if fw else None,
        fdt_prop(fw, "project-variant") if fw else None,
        fdt_prop(fw, "project-version") if fw else None,
    ) if x) or kv_get(info, "project name", "design name")
    build = kv_get(info, "built at", "build time", "build date")
    return card, project, build


def pci_numa_node(addr):
    """NUMA node of a PCI device (-1 = unknown to the kernel, None = not readable)."""
    n = read_sysfs(f"/sys/bus/pci/devices/{addr}/numa_node")
    return int(n) if n is not None and re.fullmatch(r"-?\d+", n) else None


def card_numa_node(pci_addrs, nodes):
    """NUMA node of the card: of its first endpoint with a known node, else the lowest node."""
    for addr in pci_addrs:
        n = pci_numa_node(addr)
        if n is not None and n >= 0:
            return n if n in nodes else min(nodes)
    return min(nodes)


def usable_local_cores(node, nodes):
    """(first CPU of each physical core on the node except core 0, whether core 0 was excluded)"""
    _online, phys_cores, _packages = cpu_topology()
    cpu_node = {c: n for n, cpus in nodes.items() for c in cpus}
    local = [core for core in phys_cores if cpu_node.get(core[0]) == node]
    cpu0_excluded = any(0 in core for core in local)
    return sorted(core[0] for core in local if 0 not in core), cpu0_excluded


def dma_channel_caps(rx_queues, tx_queues, n_cores, n_gls):
    """Maximum RX / TX channel counts of the DMA tests: one core per channel, the same number of
    channels on each GLS stream."""
    groups = max(1, n_gls)
    return (min(rx_queues, n_cores, (rx_queues // groups) * groups),
            min(tx_queues, n_cores, (tx_queues // groups) * groups))


# ==============================================================================
# T0: Inventory and static checks
# ==============================================================================

def run_t0(report, dev, args, pci_addrs):
    report.test_header("T0", "Inventory and static checks")
    ctx = {"pci": pci_addrs}

    # --- Card / firmware ------------------------------------------------------
    compats = fdt_compatibles(dev)
    card, project, build = card_identity(dev, args.device)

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
    for addr in pci_addrs:
        n = pci_numa_node(addr)
        label = "Card NUMA node" if len(pci_addrs) == 1 else f"NUMA node {addr}"
        if n is not None and n < 0 and len(nodes) > 1:
            report.row(label, f"{n} (unknown)", "0.." + str(max(nodes)), ok=False,
                       note="check BIOS NUMA / SNC / NPS settings")
        else:
            report.row(label, n)
    card_node = card_numa_node(pci_addrs, nodes)
    node_lines = []
    for n, cpus in nodes.items():
        mem = node_meminfo(n, "MemTotal")
        node_lines.append(f"node {n}: CPUs {fmt_cpulist(cpus)}" + (f", {mem / GIB:.0f} GiB" if mem else ""))
    report.row("Nodes", str(len(nodes)), cont=node_lines)

    # --- CPU ------------------------------------------------------------------
    online, phys_cores, packages = cpu_topology()
    usable, cpu0_excluded = usable_local_cores(card_node, nodes)
    ctx.update(node=card_node, cores=usable)

    report.t0_section("CPU")
    report.row("Model", f"{cpu_model()}, {len(packages)} socket{'s' if len(packages) != 1 else ''}")
    report.row("Physical cores / threads", f"{len(phys_cores)} / {len(online)}")
    smt = read_sysfs("/sys/devices/system/cpu/smt/active")
    smt = ("on" if smt == "1" else "off") if smt is not None else ("on" if len(online) > len(phys_cores) else "off")
    report.row("SMT", smt, note="siblings are not used by the tests" if smt == "on" else None)
    check_cpus = usable or online[:1]
    governors = {read_sysfs(f"/sys/devices/system/cpu/cpu{c}/cpufreq/scaling_governor") for c in check_cpus}
    governors.discard(None)
    if governors:
        report.row("Frequency governor", ",".join(sorted(governors)))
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
        report.row("Turbo", turbo)
    cstate = deepest_cstate(c)
    if cstate:
        report.row("Deepest enabled C-state", cstate)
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
    cap_rx, cap_tx = dma_channel_caps(rx_q, tx_q, len(usable), len(gls))
    queues_needed = max(rx_q, tx_q)
    caps = (f"DMA test cap = {cap_rx} channels" if cap_rx == cap_tx
            else f"DMA test cap = RX {cap_rx}, TX {cap_tx} channels")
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
# Main
# ==============================================================================

# --- Shared with performance_test.py ------------------------------------------

def normalize_device(device):
    """'0' -> '/dev/nfb0'"""
    return f"/dev/nfb{device}" if re.fullmatch(r"\d+", device) else device


def check_base_preconditions(device, tools=()):
    if os.geteuid() != 0:
        raise PreconditionError("must be run as root")
    try:
        import nfb  # noqa: F401
    except ImportError as e:
        raise PreconditionError(f"python package 'nfb' not available ({e})")
    missing = [t for t in tools if shutil.which(t) is None]
    if missing:
        raise PreconditionError(f"missing tools: {', '.join(missing)}")
    if not os.path.exists(device):
        raise PreconditionError(f"device {device} does not exist")


def open_card(device):
    """(nfb device, PCI addresses of the card)"""
    import nfb
    try:
        dev = nfb.open(device)
    except Exception as e:
        raise PreconditionError(f"cannot open {device}: {e}")
    return dev, card_pci_addrs(device)


def start_report(report, args, prefix, script_version):
    """Fill the common report metadata; return (host, start time)."""
    now = datetime.datetime.now()
    host = socket.gethostname().partition(".")[0]
    report.json_path = args.output or f"{prefix}_{host}_{now:%Y%m%d-%H%M}.json"
    report.data["meta"].update(script_version=script_version, host=host,
                               date=now.isoformat(timespec="seconds"), device=args.device)
    return host, now


def print_header(report, title, right, host, now, device, pci, script_version, assumptions=()):
    report.banner(f" {title}", right)
    report.line(f" {'Host':<12}: {host:<24} {'Date':<7}: {now:%Y-%m-%d %H:%M:%S}")
    dev_text = f"{device} ({', '.join(pci)})" if pci else device
    report.line(f" {'Device':<12}: {dev_text:<24} {'Script':<7}: {script_version}")
    for i, text in enumerate(assumptions):
        report.line(f" {'Assumptions' if i == 0 else '':<12}{':' if i == 0 else ' '} {text}")


def print_footer(report, start, errors):
    report.line()
    report.line("=" * WIDTH)
    report.line(f" Done in {fmt_duration(time.monotonic() - start)}. Report: {report.json_path}")
    if report.marks:
        report.line(f" Items marked '!' differ from the expected value: {report.marks}")
    if errors:
        report.line(f" Measurement errors: {len(errors)} (see above)")
    report.line("=" * WIDTH)


def _on_sigterm(_signum, _frame):
    raise Terminated()


def run_main(run, args, report):
    """Run `run(args, report, start)`, map the exceptions to exit codes and write the JSON report."""
    signal.signal(signal.SIGTERM, _on_sigterm)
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


# --- server_check.py ------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        prog="server_check.py",
        description="Check the server properties that limit the DMA throughput of the card and run "
                    "the host micro-benchmarks. The DMA throughput is measured by performance_test.py.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes: 0 completed, 1 measurement failed, 2 precondition failed, 130 interrupted.",
    )
    parser.add_argument("-d", "--device", default="/dev/nfb0", help="NFB device (default: /dev/nfb0)")
    parser.add_argument("--no-bench", action="store_true", help="skip the T1 host micro-benchmarks")
    parser.add_argument("--line-rate", type=float, help="aggregate Ethernet line rate of the card [Gbps] "
                                                         "(default: from nfb-eth)")
    parser.add_argument("-o", "--output", help="JSON report path (default: ./server_check_<host>_<time>.json)")
    args = parser.parse_args()
    args.device = normalize_device(args.device)
    return args


def run(args, report, start):
    check_base_preconditions(args.device)
    host, now = start_report(report, args, "server_check", VERSION)
    report.data["meta"]["tests"] = ["t0"] + ([] if args.no_bench else ["t1"])
    dev, pci = open_card(args.device)
    report.data["meta"]["pci"] = pci

    print_header(report, "Server + card check", "", host, now, args.device, pci, VERSION)

    ctx = run_t0(report, dev, args, pci)
    if not args.no_bench:
        run_t1(report, ctx)

    errors = report.data["errors"]
    print_footer(report, start, errors)
    return EXIT_MEASUREMENT_ERROR if errors else EXIT_OK


def main():
    args = parse_args()
    return run_main(run, args, Report({"t0": {}, "t1": {}}))


if __name__ == "__main__":
    sys.exit(main())
