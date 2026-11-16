# powerline-monitor — phase 1

One container, two tools, because TP-Link adapters use two different chip families:

| Tool | Chips | Your adapters (likely) |
|---|---|---|
| `pla-util` | Broadcom | TL-PA9020P, probably TL-PA717 |
| open-plc-utils (`plcstat`, `plcID`, ...) | Qualcomm Atheros | TL-PA411 (probably) |

Status: open-plc-utils is verified to compile. The combined image has NOT been
built or run end to end — the first `docker compose build` is its first test.
If the build fails, paste the error.

## Run (on 192.168.0.99)

    docker compose up -d --build
    docker exec powerline-monitor probe.sh br0 > probe-all.txt

Use `br0` (your bridge), not `enp1s0`: the NIC is a bridge port, so replies are
captured by the bridge before a raw socket on enp1s0 can see them.
The container needs `network_mode: host` + `NET_RAW`: powerline management is raw
Ethernet (ethertype 0x88E1), not IP.

To query one adapter by MAC instead of broadcast:

    docker exec powerline-monitor probe.sh br0 AA:BB:CC:DD:EE:FF

## Safety

`probe.sh` only runs read commands. pla-util also has `reset`, `restart`,
`set-nmk` and `set-hfid`, which change adapters — don't run those by accident.

## Handy commands

    docker exec powerline-monitor pla-util -i br0 -t 2000 discover
    docker exec powerline-monitor pla-util -i br0 -t 2000 get-network-info any
    docker exec powerline-monitor pla-util -i br0 -t 2000 get-network-stats
    docker exec powerline-monitor pla-util --help
