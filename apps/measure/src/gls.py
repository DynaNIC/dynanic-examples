# gls.py: Minimal control of the GEN_LOOP_SWITCH (GLS) firmware component.
# Copyright (C) DynaNIC Semiconductors, Ltd. - All Rights Reserved
# SPDX-License-Identifier: BSD-3-Clause
#
# Unauthorized copying of this file, via any medium is strictly prohibited.
# Proprietary and confidential, additional license terms may apply.
#
# Self-contained replacement for the parts of the Python OFM package
# (ofm.comp.mfb_tools.debug.gen_loop_switch) used by the measure script.
# The only dependency is python-nfb.
#
# GLS block diagram (see the gen_loop_switch component documentation):
#
#                          Left2Right GLS Stream (l2r)
#                   ----------------------------------->>
#                      +--------+  +---\
#                      | RX Gen +--+ 1  \             +---\
#   ETH_RX             +--------+  |MUX_C+------------+ 0  \               DMA_RX
#   >-----------------------+------+ 0  /             |MUX_A+--------------->
#                           |      +---/          +---+ 1  /
#                           |                     |   +---/
#                    /---+  |                     |
#   <-------------- /  1 +--+          /---+      |
#   ETH_TX         +MUX_B|            /  0 +------+-----------------------<
#                   \  0 +-----------+MUX_D|  +--------+                  DMA_TX
#                    \---+            \  1 +--+ TX Gen |
#                                      \---+  +--------+
#                   <<-----------------------------------
#                          Right2Left GLS Stream (r2l)

import re
import time

import nfb


class MfbGenerator(nfb.BaseComp):
    """MFB Generator inside the GLS (subset of registers)."""

    DT_COMPATIBLE = "cesnet,ofm,mfb_generator"

    _REG_CONTROL = 0x00
    _REG_LENGTH  = 0x04

    _BIT_ENABLE     = 0
    _BIT_GENERATING = 1

    # How long to wait for the generator to acknowledge enable/disable.
    TIMEOUT = 1.0

    @property
    def enabled(self) -> bool:
        """The generator is enabled."""
        return bool(self._comp.get_bit(self._REG_CONTROL, self._BIT_ENABLE))

    @enabled.setter
    def enabled(self, en: bool) -> None:
        """Enable/disable the generator and wait until it starts/stops generating."""
        en = bool(en)
        self._comp.write32(self._REG_CONTROL, int(en))
        deadline = time.monotonic() + self.TIMEOUT
        while self.generating != en:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"MFB generator {self._node.name} did not "
                    f"{'start' if en else 'stop'} generating"
                )

    @property
    def generating(self) -> bool:
        """Frames are being generated."""
        return bool(self._comp.get_bit(self._REG_CONTROL, self._BIT_GENERATING))

    @property
    def frame_length(self) -> int:
        """Length of the generated frames in bytes (without FCS)."""
        return self._comp.read32(self._REG_LENGTH)

    @frame_length.setter
    def frame_length(self, length: int) -> None:
        self._comp.write32(self._REG_LENGTH, length)


class GlsStream:
    """One direction of the GLS: left2right (to DMA RX) or right2left (to ETH TX)."""

    # Generator MUX inputs
    MUX_GEN_RX_STREAM = 0
    MUX_GEN_GENERATOR = 1
    MUX_GEN_PLAYER    = 2

    def __init__(self, gls, gen_name: str, gen_mux_reg: int, loop_mux_reg: int):
        self._comp = gls._comp
        self._gen_mux = gen_mux_reg
        self._loop_mux = loop_mux_reg
        self.gen = MfbGenerator(dev=gls._dev, node=gls._node.get_subnode(gen_name))

    @property
    def mux_generator(self) -> int:
        """Generator MUX: 0 - RX stream (default), 1 - MFB Generator, 2 - Frame Player."""
        return self._comp.read32(self._gen_mux)

    @mux_generator.setter
    def mux_generator(self, n: int) -> None:
        self._comp.write32(self._gen_mux, n)

    @property
    def mux_loopback(self) -> int:
        """Loopback MUX: 0 - output of the Generator MUX (default), 1 - loopback."""
        return self._comp.read32(self._loop_mux)

    @mux_loopback.setter
    def mux_loopback(self, n: int) -> None:
        self._comp.write32(self._loop_mux, n)

    def gen_start(self, length: int | None = None, en_path: bool = False) -> None:
        """Start the generator; optionally set frame length and route it to the output."""
        if en_path:
            self.mux_loopback = 0
            self.mux_generator = self.MUX_GEN_GENERATOR
        if length is not None:
            self.gen.frame_length = length
        self.gen.enabled = True

    def gen_stop(self, rst_path: bool = False) -> None:
        """Stop the generator; optionally return both MUXes to their default state."""
        self.gen.enabled = False
        if rst_path:
            self.mux_loopback = 0
            self.mux_generator = self.MUX_GEN_RX_STREAM


class GenLoopSwitch(nfb.BaseComp):
    """Generator/Loopback Switch firmware component.

    Example:
        gls = GenLoopSwitch(dev="/dev/nfb0", index=0)
        gls.l2r.gen_start(length=508, en_path=True)   # generate frames to DMA RX
        ...
        gls.l2r.gen_stop(rst_path=True)
    """

    DT_COMPATIBLE = "cesnet,ofm,gen_loop_switch"

    _REG_MUX_A = 0x00  # Loopback MUX,  left2right
    _REG_MUX_B = 0x04  # Loopback MUX,  right2left
    _REG_MUX_C = 0x08  # Generator MUX, left2right
    _REG_MUX_D = 0x0C  # Generator MUX, right2left

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Subnode names are taken from the Device Tree.
        self.l2r = GlsStream(self, "mfb_gen2dma", self._REG_MUX_C, self._REG_MUX_A)
        self.r2l = GlsStream(self, "mfb_gen2eth", self._REG_MUX_D, self._REG_MUX_B)

    def reset(self) -> None:
        """Stop both generators and return all MUXes to their default state."""
        for stream in (self.l2r, self.r2l):
            stream.gen_stop(rst_path=True)


def count(dev) -> int:
    """Return the number of GLS instances (dbg_gls<N> nodes) in the firmware."""
    if isinstance(dev, str):
        dev = nfb.open(dev)

    bar0 = dev.fdt.get_node("firmware").get_subnode("mi_pci0_bar0")
    pattern = re.compile(r"^dbg_gls\d+$")
    return sum(1 for node in bar0.nodes if pattern.match(node.name))


def open_all(dev) -> list[GenLoopSwitch]:
    """Open all GLS instances of the device (path or nfb device object)."""
    if isinstance(dev, str):
        dev = nfb.open(dev)

    return [GenLoopSwitch(dev=dev, index=i) for i in range(count(dev))]
