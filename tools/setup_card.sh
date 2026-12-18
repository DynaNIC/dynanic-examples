#!/bin/bash
# setup_card.sh: Prepare the card and the hugepages for running the examples.
# Copyright (C) DynaNIC Semiconductors, Ltd. - All Rights Reserved
# SPDX-License-Identifier: BSD-3-Clause
# Author(s): Pavlina Patova <patova@dyna-nic.com>

set -e

HUGEPAGES_GB=4

usage() {
    cat <<USAGE
Usage: $(basename "$0") [-d DEVICE] [-l 0|all|none] [-e 0|all|none] [-h]

Prepare the card for running the examples. Every command is printed before it
is executed. The script can be run repeatedly, also between the examples.

  1. Turn the PMA local loopback off and disable all Ethernet interfaces
  2. Reserve ${HUGEPAGES_GB} GB of 1G hugepages (skipped if already reserved, uses sudo)
  3. Turn the PMA local loopback on for the selected interfaces
  4. Enable the selected Ethernet interfaces
  5. Reset the Ethernet and DMA counters

Options:
  -d, --device DEVICE    NFB device. Default: /dev/nfb0
  -l, --loopback MODE    Interfaces which receive their own transmitted packets:
                           0     only interface 0 (default)
                           all   all interfaces
                           none  no interface, packets come from the network
  -e, --enable MODE      Interfaces to enable:
                           0     only interface 0 (default)
                           all   all interfaces
                           none  no interface
  -h, --help             Show this help
USAGE
}

die() {
    echo "ERROR: $*" >&2
    exit 1
}

run() {
    local arg line="+"
    for arg in "$@"; do
        [[ $arg == *" "* ]] && arg="\"$arg\""
        line+=" $arg"
    done
    echo "$line"
    "$@" || die "the command above failed"
}

# dpdk-hugepages.py releases the current pages first, which must not happen
# under a running DPDK application.
hugepages_ready() {
    local count
    grep -q ' hugetlbfs .*pagesize=1024M' /proc/mounts || return 1
    for count in /sys/devices/system/node/node*/hugepages/hugepages-1048576kB/nr_hugepages; do
        [[ -r $count && $(<"$count") -ge $HUGEPAGES_GB ]] || return 1
    done
}

device=/dev/nfb0
loopback=0
enable=0

while [[ $# -gt 0 ]]; do
    case $1 in
        -d|--device|-l|--loopback|-e|--enable)
            [[ $# -ge 2 ]] || die "option $1 needs a value"
            case $1 in
                -d|--device) device=$2 ;;
                -l|--loopback) loopback=$2 ;;
                -e|--enable) enable=$2 ;;
            esac
            shift 2
            ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done

case $loopback in
    0|all|none) ;;
    *) die "--loopback must be 0, all or none" ;;
esac

case $enable in
    0|all|none) ;;
    *) die "--enable must be 0, all or none" ;;
esac

for tool in nfb-eth nfb-dma dpdk-hugepages.py; do
    command -v "$tool" > /dev/null || die "$tool not found, is the DYNANIC package installed?"
done

# Start from a known state, the selected interfaces are turned on below
run nfb-eth -d "$device" -Pc "-PMA local loopback"
run nfb-eth -d "$device" -e 0

if hugepages_ready; then
    echo "Hugepages are already reserved"
else
    run sudo dpdk-hugepages.py -p 1G --setup "${HUGEPAGES_GB}G"
fi

case $loopback in
    0) run nfb-eth -d "$device" -i 0 -Pc "+PMA local loopback" ;;
    all) run nfb-eth -d "$device" -Pc "+PMA local loopback" ;;
esac

case $enable in
    0) run nfb-eth -d "$device" -i 0 -e 1 ;;
    all) run nfb-eth -d "$device" -e 1 ;;
esac

run nfb-eth -d "$device" -R
run nfb-dma -d "$device" -R

echo "The card is ready"
