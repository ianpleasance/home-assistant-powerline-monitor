# powerline-monitor

Polls TP-Link powerline adapters and publishes them to MQTT so Home Assistant
auto-creates devices and sensors.

Phase 1 (done): probe tools. Phase 2 (this): MQTT + HA discovery.

## Tools in the image

| Tool | Chips | Used for |
|---|---|---|
| `pla-util` | Broadcom (TL-PA9020P, TL-PA717) | the monitor |
| open-plc-utils (`plcstat`, ...) | Qualcomm Atheros | probing only; no adapter has needed it so far |

## Setup (on 192.168.0.99)

    cp .env.example .env && nano .env      # set MQTT_USER / MQTT_PASSWORD
    docker compose up -d --build --remove-orphans
    docker logs -f powerline-monitor

In Home Assistant the MQTT integration must be set up against the same Mosquitto.
Devices appear automatically (Settings > Devices > MQTT).

## What you get, per adapter (one HA device each)

- **Online** (connectivity): answers queries and is joined to a powerline network
- **Network role**: CCO or STA (diagnostic)
- **Linked peers**: peers with a measured link (diagnostic)
- **PHY rate to <adapter>** (Mbit/s): one per other adapter on the same network.
  Each adapter reports its own "to" rate, so both directions of a link are measured
  from their own side.

State topics: `powerline/<mac-no-colons>/state` (retained). Availability:
`powerline/bridge/status` — if the container dies, entities go *unavailable*
(not "off"), so a dead monitor can't look like a dead powerline.

## Config

`config/adapters.json` lists adapters (MAC, name, model, network). No keys or
passwords are stored or needed. To add the Spare PA9020P (98:48:27:BF:14:60)
or anything else, add an entry and restart.

## Notes / limitations

- PHY rates are averages reported by the adapters. An idle link may show no value
  (unknown) until there is traffic between the pair.
- The TL-PA411 (probably Qualcomm) isn't covered by pla-util; it's not in the config.
- Read-only: only `get-network-info` and `get-network-stats` are ever run.

## Tests

    python3 -I -m unittest discover -s tests -v

## Probing by hand

    docker exec powerline-monitor probe.sh br0
    docker exec powerline-monitor pla-util -i br0 -t 2000 -p 98:48:27:BF:06:1F get-network-stats
