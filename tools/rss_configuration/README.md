# DYNANIC RSS Configuration Tool

This Python script configures Receive Side Scaling (RSS) for the DYNANIC FPGA firmware. It allows you to define hash functions, hash keys, packet input configurations, and manage the Redirection Table (RETA) across Ethernet channels.

This script is based on the RSS configuration tool by CESNET.

An example of a configuration file is in `rss_conf.yaml`.

## Requirements

* Python 3
* `nfb` package
* `PyYAML`

## Usage

Run the script via the command line to apply configurations, modify the RETA table, or dump the current state.

```bash
# Apply a YAML configuration file (Recommended)
./rss_ctl.py --rss_conf rss_conf.yaml

# Dump the current RSS configuration (Default)
./rss_ctl.py -d /dev/nfb0 -i 0 --dump

# Reset RETA table for a specific interface (e.g., interface 0 to value 1)
./rss_ctl.py --reta_rst 0 1

# Edit a specific RETA item (interface 0, index 5, queue 2)
./rss_ctl.py --reta_edit 0 5 2

```

**Global Options:**

* `-d, --device`: Path to the NFB device (default: `/dev/nfb0`).
* `-i, --index`: Index of the RSS component (relative to the APP core, default: `0`).

## YAML Configuration File

The script uses a YAML file to apply bulk configurations. Key parameters include:

* **`ifc`**: Ethernet channel to configure (`all` or a specific integer).
* **`input_conf`**: Packet types and fields used for hashing (e.g., `ipv4`, `ipv6`, `sorted_input`, `nonfrag_ipv4_tcp`).
* **`hash_type`**: Algorithm used (`toeplitz` or `simple_xor`).
* **`hash_key`**: 40-byte hex value, `default`, or `symmetric`.
* **`reta`**: Defines the automatic distribution range (`queue_min` to `queue_max`). The values are DMA channels, see below.

## RETA values and DPDK queues

The RETA holds absolute DMA channel numbers of the card, not the queue numbers of a DPDK port. The DPDK driver interleaves the channels between the ports, so on a card with two ports:

| DPDK port | Queue 0 | Queue 1 | Queue 2 | Queue n |
| --- | --- | --- | --- | --- |
| 0 | channel 0 | channel 2 | channel 4 | channel 2n |
| 1 | channel 1 | channel 3 | channel 5 | channel 2n + 1 |

Range 1 to 7 from `rss_conf.yaml` therefore also sends packets received on Ethernet interface 0 to channels 1, 3, 5 and 7. An application reading only DPDK port 0 does not get them. With the NDP tools, which use the channel numbers directly, the range can be used as it is.

* A DPDK application writes its own RETA when it starts a port. Run `rss_ctl.py` after the application has started, earlier changes are overwritten.
* To see which channels a DPDK port uses, start the application and print the RETA with `--dump`.
* To use only some of the channels in a range, set the items one by one with `--reta_edit`.
* If the firmware has one RSS component per Ethernet interface, `ifc: all` covers only the component selected by `--index`. Configure the other one with `-i 1`.
