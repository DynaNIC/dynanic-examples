# ndp_rss

Configures RSS on every Ethernet channel of the card: sets the hash input, a symmetric
hash key and fills the redirection table (RETA) with a range of RX queues.
With `-p` it only prints the current configuration.

## Build

```bash
gcc -O2 -o ndp_rss ndp_rss.c $(pkg-config --cflags --libs nfb-framework)
```

## Usage

```bash
./ndp_rss              # every port gets its own share of the RX queues
./ndp_rss -c 0 -q 0-3  # port 0 (component 0): spread the traffic over RX queues 0-3
./ndp_rss -p           # print the configuration
```

- `-d path` -- the NFB device (default `/dev/nfb0`).
- `-c index` -- configure or print only this RSS component. All components by default.
- `-q first-last` -- the RX queues that get the traffic. Without it, the RX queues are
  split evenly among the components. With `-q` and without `-c`, all components get the same range.
- `-i mask` -- the hash input bit mask (default `0x105`: sorted input, IPv4, IPv6).
- `-p` -- only print the hash input, the key and the RETA of every Ethernet channel.

On a card with two Ethernet ports and 32 RX queues, port 0 uses the queues 0-15
and port 1 the queues 16-31:

```text
RSS component 0: 1 channels, input 0x00000105, queues 0-15
RSS component 1: 1 channels, input 0x00000105, queues 16-31
```

The configuration stays in the card until it is changed again (for example by
a DPDK application or `rss_ctl.py`).
