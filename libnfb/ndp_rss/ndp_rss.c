/* ndp_rss.c: Configure RSS of the card with libnfb.
* Copyright (C) DynaNIC Semiconductors, Ltd. - All Rights Reserved
* SPDX-License-Identifier: BSD-3-Clause
* Author: Pavlina Patova <patova@dyna-nic.com>, December 2026
*
* Unauthorized copying of this file, via any medium is strictly prohibited.
* Proprietary and confidential, additional license terms may apply.
*/

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include <nfb/nfb.h>
#include <nfb/ndp.h>
#include <nfb/fdt.h>
#include <netcope/nic_rss.h>

/* Bits of the hash input configuration in the DYNANIC firmware */
#define RSS_IN_SORTED   (1u << 0)    /* sort addresses and ports first: symmetric hash */
#define RSS_IN_IPV4     (1u << 2)    /* IPv4: hash from the IP addresses */
#define RSS_IN_IPV6     (1u << 8)    /* IPv6: hash from the IP addresses */

/* The number of Ethernet channels of the component: the upper 16 bits of the status register */
static int rss_channels(struct nc_nic_rss *rss)
{
    return nfb_comp_read32(nfb_user_to_comp(rss), 0x08) >> 16;
}

/* Set the hash input, a symmetric key and spread the RETA over queues qmin..qmax. */
static int rss_configure(struct nc_nic_rss *rss, uint32_t input, int qmin, int qmax)
{
    unsigned char key[64];
    int key_size = nc_nic_rss_get_key_size(rss);
    int ret = 0;

    if (key_size > (int)sizeof(key))
        return -EINVAL;
    for (int i = 0; i < key_size; i++)     /* symmetric Toeplitz key 6d 5a 6d 5a ... */
        key[i] = (i % 2) ? 0x5a : 0x6d;

    for (int ch = 0; ch < rss_channels(rss) && ret == 0; ch++) {
        ret = nc_nic_rss_write_key(rss, ch, key, key_size);   /* also selects Toeplitz */
        if (ret == 0)
            ret = nc_nic_rss_set_input(rss, ch, input);
        for (int i = 0; i < nc_nic_rss_get_reta_size(rss) && ret == 0; i++)
            ret = nc_nic_rss_set_reta(rss, ch, i, qmin + i % (qmax - qmin + 1));
    }
    return ret;
}

/* Print the hash input, the key and the RETA of every channel. */
static int rss_print(struct nc_nic_rss *rss)
{
    unsigned char key[64];
    int key_size = nc_nic_rss_get_key_size(rss);
    uint32_t input;
    int queue = 0, ret = 0;

    if (key_size > (int)sizeof(key))
        return -EINVAL;

    for (int ch = 0; ch < rss_channels(rss) && ret == 0; ch++) {
        ret = nc_nic_rss_get_input(rss, ch, &input);
        if (ret == 0)
            ret = nc_nic_rss_read_key(rss, ch, key, key_size);
        if (ret != 0)
            break;

        printf("  channel %d\n    input 0x%08x\n    key  ", ch, input);
        for (int i = 0; i < key_size; i++)
            printf(" %02x", key[i]);
        printf("\n    reta ");
        for (int i = 0; i < nc_nic_rss_get_reta_size(rss) && ret == 0; i++) {
            ret = nc_nic_rss_get_reta(rss, ch, i, &queue);
            printf("%s %d", (i && i % 16 == 0) ? "\n         " : "", queue);
        }
        printf("\n");
    }
    return ret;
}

static void usage(const char *prog)
{
    fprintf(stderr,
            "Usage: %s [-d device] [-c component] [-q first-last] [-i input] [-p]\n"
            "  -d device      NFB device (default %s)\n"
            "  -c component   index of the RSS component (default all)\n"
            "  -q first-last  range of RX queues to spread the traffic over\n"
            "                 (default: the RX queues split evenly among the components)\n"
            "  -i input       hash input bit mask (default 0x%x: sorted input, IPv4, IPv6)\n"
            "  -p             only print the current configuration\n",
            prog, nfb_default_dev_path(), RSS_IN_SORTED | RSS_IN_IPV4 | RSS_IN_IPV6);
}

int main(int argc, char *argv[])
{
    const char *path = nfb_default_dev_path();
    uint32_t input = RSS_IN_SORTED | RSS_IN_IPV4 | RSS_IN_IPV6;
    int qmin = 0, qmax = -1, comp = -1, print_only = 0, found = 0, ncomp = 0, nrx, opt, ret = 0;
    struct nfb_device *dev;

    while ((opt = getopt(argc, argv, "d:c:q:i:ph")) != -1) {
        switch (opt) {
        case 'd':
            path = optarg;
            break;
        case 'c':
            comp = atoi(optarg);
            break;
        case 'q':
            if (sscanf(optarg, "%d-%d", &qmin, &qmax) != 2) {
                usage(argv[0]);
                return 1;
            }
            break;
        case 'i':
            input = strtoul(optarg, NULL, 0);
            break;
        case 'p':
            print_only = 1;
            break;
        default:
            usage(argv[0]);
            return opt == 'h' ? 0 : 1;
        }
    }

    dev = nfb_open(path);
    if (dev == NULL) {
        perror("nfb_open");
        return 1;
    }

    nrx = ndp_get_rx_queue_count(dev);
    if (qmax >= 0 && (qmin < 0 || qmin > qmax || qmax >= nrx)) {
        fprintf(stderr, "Invalid queue range %d-%d, the card has %d RX queues\n", qmin, qmax, nrx);
        nfb_close(dev);
        return 1;
    }

    /* The firmware can have several RSS components, each for its own Ethernet channels. */
    while (nfb_comp_find(dev, COMP_CESNET_NIC_RSS, ncomp) >= 0)
        ncomp++;

    for (int idx = 0; idx < ncomp && ret == 0; idx++) {
        int node = nfb_comp_find(dev, COMP_CESNET_NIC_RSS, idx);
        int first = qmin, last = qmax;
        struct nc_nic_rss *rss;

        if (comp >= 0 && idx != comp)
            continue;
        if (qmax < 0) {                 /* default: an equal share of the queues */
            first = idx * (nrx / ncomp);
            last = first + nrx / ncomp - 1;
        }
        rss = nc_nic_rss_open(dev, node);
        if (rss == NULL) {
            fprintf(stderr, "Cannot open RSS component %d\n", idx);
            ret = -ENODEV;
            break;
        }
        found++;

        if (print_only) {
            printf("RSS component %d\n", idx);
            ret = rss_print(rss);
        } else {
            ret = rss_configure(rss, input, first, last);
            if (ret == 0)
                printf("RSS component %d: %d channels, input 0x%08x, queues %d-%d\n",
                       idx, rss_channels(rss), input, first, last);
        }
        nc_nic_rss_close(rss);
    }

    if (ret != 0)
        fprintf(stderr, "RSS access failed: %s\n", strerror(-ret));
    else if (found == 0)
        fprintf(stderr, "The firmware has no RSS component%s\n", comp >= 0 ? " with this index" : "");

    nfb_close(dev);
    return ret == 0 && found > 0 ? 0 : 1;
}
