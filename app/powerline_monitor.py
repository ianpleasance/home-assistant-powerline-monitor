#!/usr/bin/env python3
"""Poll TP-Link (Broadcom) powerline adapters with pla-util and publish to MQTT
with Home Assistant MQTT discovery.

Each configured adapter is queried directly by MAC (unicast), including adapters
that are only reachable over the powerline. Per adapter we publish:
  - online (reachable and joined to a powerline network)
  - network role (CCO / STA)
  - number of peers with a measured link
  - PHY rate (Mbit/s) from this adapter to each other adapter on its network

Only read-only pla-util commands are used (get-network-info, get-network-stats).
"""
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger("powerline-monitor")

BASE = "powerline"
DISCOVERY_PREFIX = "homeassistant"
BRIDGE_STATUS = f"{BASE}/bridge/status"
# Home Assistant builds entity IDs from the device name, so this prefix makes every
# entity start with "powerline_" (e.g. sensor.powerline_kitchen_phy_rate_to_living_room).
DEVICE_PREFIX = "Powerline "
HFID_REFRESH_S = 3600  # the firmware identifier hardly ever changes

# --------------------------------------------------------------------------
# Parsing pla-util text output
# --------------------------------------------------------------------------
_KV = re.compile(r"^\s*([^:]+?):\s*(.*?)\s*$")
_MBPS = re.compile(r"^(\d+(?:\.\d+)?)\s*Mbps$")


def _mbps(value):
    m = _MBPS.match(value)
    if not m:
        return None
    f = float(m.group(1))
    return int(f) if f.is_integer() else f


def parse_stats(text):
    """get-network-stats -> [{"peer": mac, "tx": Mbps|None, "rx": Mbps|None}].
    tx = this adapter -> peer ("to DA"), rx = peer -> this adapter ("from DA")."""
    links, cur = [], None
    for line in (text or "").splitlines():
        m = _KV.match(line)
        if not m:
            continue
        key, val = m.group(1), m.group(2)
        if key.startswith("Destination Address"):
            cur = {"peer": val.lower(), "tx": None, "rx": None}
            links.append(cur)
        elif cur is not None and key == "Avg PHY Data Rate to DA":
            cur["tx"] = _mbps(val)
        elif cur is not None and key == "Avg PHY Data Rate from DA":
            cur["rx"] = _mbps(val)
    return links


def parse_networks(text):
    """get-network-info -> list of dicts with lower-cased keys."""
    nets, cur = [], None
    for line in (text or "").splitlines():
        m = _KV.match(line)
        if not m:
            continue
        key, val = m.group(1), m.group(2)
        if re.fullmatch(r"Network \d+", key):
            cur = {}
            nets.append(cur)
        elif cur is not None:
            cur[key.lower()] = val
    return nets


_SIGNAL_UPPER = re.compile(r"<=\s*(-?\d+)\s*dB")


def signal_upper_db(text):
    """Signal level band -> upper edge in dB (higher is better).
    '-10 dB < SL <= 0 dB' -> 0, '-15 dB < SL <= -10 dB' -> -10, 'SL <= -75 dB' -> -75,
    'not available' -> None. The adapter only reports a 5 dB band, not an exact level."""
    m = _SIGNAL_UPPER.search(text or "")
    return int(m.group(1)) if m else None


def parse_discover_list(text):
    """get-discover-list -> stations this adapter hears, on its own and other networks:
    [{"mac", "same_network": bool, "snid": str|None, "signal": dB|None}]."""
    stations, cur = [], None
    for line in (text or "").splitlines():
        m = _KV.match(line)
        if not m:
            continue
        key, val = m.group(1), m.group(2)
        if re.fullmatch(r"Station \d+", key):
            cur = {"mac": None, "same_network": False, "snid": None, "signal": None}
            stations.append(cur)
        elif re.fullmatch(r"Network \d+", key):
            cur = None  # the network section follows the station list
        elif cur is not None:
            if key == "MAC Address":
                cur["mac"] = val.lower()
            elif key == "Same Network":
                cur["same_network"] = val.upper() == "YES"
            elif key == "SNID":
                cur["snid"] = val
            elif key == "Signal Level":
                cur["signal"] = signal_upper_db(val)
    return [s for s in stations if s["mac"]]


# --------------------------------------------------------------------------
# Running pla-util
# --------------------------------------------------------------------------
def make_runner(iface, timeout_ms):
    def run(mac, command):
        argv = ["pla-util", f"--interface={iface}", f"--timeout={timeout_ms}",
                f"--pla={mac}", *shlex.split(command)]
        try:
            p = subprocess.run(argv, capture_output=True, text=True,
                               timeout=timeout_ms / 1000 * 4 + 5)
        except subprocess.TimeoutExpired:
            log.debug("timeout running %s", argv)
            return None
        if p.returncode != 0 or not p.stdout.strip():
            log.debug("pla-util failed rc=%s stderr=%r", p.returncode, p.stderr.strip())
            return None
        return p.stdout
    return run


# --------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------
def mac_nc(mac):
    return mac.lower().replace(":", "")


class Monitor:
    def __init__(self, adapters, runner, client):
        self.adapters = [dict(a, mac=a["mac"].lower()) for a in adapters]
        self.by_mac = {a["mac"]: a for a in self.adapters}
        self.run = runner
        self.client = client
        self._warned_unknown = set()
        self._hfid = {}  # mac -> (identifier, monotonic time fetched)
        self.tries = int(os.environ.get("QUERY_TRIES", "3"))
        self.retry_delay = 1.0  # seconds between attempts

    def run_retry(self, adapter, command, usable):
        """Run a query, retrying while the result is not usable.

        A single missed management frame (powerline is lossy) must not flip an
        adapter offline or drop its links for a whole poll. Returns the last
        output, which may be unusable if every attempt failed."""
        out = None
        for attempt in range(1, self.tries + 1):
            out = self.run(adapter["mac"], command)
            if usable(out):
                if attempt > 1:
                    log.warning("%s: %s succeeded on attempt %d", adapter["name"], command, attempt)
                return out
            if attempt < self.tries:
                time.sleep(self.retry_delay)
        log.warning("%s: %s gave no usable result after %d attempts",
                    adapter["name"], command, self.tries)
        return out

    # ---- polling ---------------------------------------------------------
    def firmware(self, mac):
        """Manufacturer HFID (the tpver_... string), cached; kept if a refresh fails."""
        value, stamp = self._hfid.get(mac, (None, None))
        if stamp is None or time.monotonic() - stamp > HFID_REFRESH_S:
            raw = self.run(mac, "get-hfid manufacturer")
            first = raw.strip().splitlines()[0].strip() if raw and raw.strip() else None
            value = first or value
            self._hfid[mac] = (value, time.monotonic())
        return value

    def coordinator_name(self, adapter, joined):
        """Name of the adapter coordinating this adapter's network (the CCo)."""
        if joined.get("station role") == "CCO":
            return adapter["name"]
        cco = (joined.get("cco mac address") or "").lower()
        if not cco or cco == "00:00:00:00:00:00":
            return None
        return self.by_mac.get(cco, {}).get("name", cco)

    def poll(self, adapter):
        mac = adapter["mac"]
        info = self.run_retry(adapter, "get-network-info", lambda o: bool(parse_networks(o)))
        joined = next((n for n in parse_networks(info)
                       if n.get("status") == "JOINED"), None)
        if joined is None:
            return {"online": False, "role": None, "network_id": None,
                    "coordinator": None, "firmware": self._hfid.get(mac, (None,))[0],
                    "other_networks": None, "peer_count": 0, "links": {}}
        stats = self.run_retry(adapter, "get-network-stats", lambda o: bool(parse_stats(o)))
        links = {}
        for link in parse_stats(stats):
            if link["peer"] not in self.by_mac and link["peer"] not in self._warned_unknown:
                self._warned_unknown.add(link["peer"])
                log.warning("%s reports a peer not in adapters.json: %s", adapter["name"], link["peer"])
            links[link["peer"]] = {"tx": link["tx"], "rx": link["rx"], "signal": None}
        peer_count = len(links)

        # Signal level per peer, and how many foreign networks this adapter can hear.
        raw = self.run(mac, "get-discover-list")
        stations = parse_discover_list(raw)
        other_networks = None if raw is None else len(
            {s["snid"] for s in stations if not s["same_network"] and s["snid"]})
        for s in stations:
            if s["same_network"]:
                links.setdefault(s["mac"], {"tx": None, "rx": None, "signal": None})["signal"] = s["signal"]

        return {"online": True,
                "role": joined.get("station role"),
                "network_id": (joined.get("nid") or "").split(" ")[0] or None,
                "coordinator": self.coordinator_name(adapter, joined),
                "firmware": self.firmware(mac),
                "other_networks": other_networks,
                "peer_count": peer_count,
                "links": links}

    def poll_all(self):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for a in self.adapters:
            state = self.poll(a)
            state["updated"] = now
            self.publish(f"{BASE}/{mac_nc(a['mac'])}/state", json.dumps(state))
            log.info("%-12s online=%s role=%s links=%s", a["name"], state["online"],
                     state["role"], {self.by_mac.get(p, {}).get("name", p): l["tx"]
                                     for p, l in state["links"].items()})

    # ---- MQTT ------------------------------------------------------------
    def publish(self, topic, payload, retain=True):
        self.client.publish(topic, payload, qos=1, retain=retain)

    def discovery_messages(self):
        """Yield (topic, payload-dict) for every HA discovery entity."""
        for a in self.adapters:
            node = f"powerline_{mac_nc(a['mac'])}"
            state_topic = f"{BASE}/{mac_nc(a['mac'])}/state"
            device = {
                "identifiers": [node],
                "connections": [["mac", a["mac"]]],
                "name": f"{DEVICE_PREFIX}{a['name']}",
                "manufacturer": "TP-Link",
                "model": a.get("model", "Powerline adapter"),
            }
            common = {"device": device, "state_topic": state_topic,
                      "origin": {"name": "powerline-monitor"},
                      "has_entity_name": True,
                      "availability_topic": BRIDGE_STATUS}
            yield (f"{DISCOVERY_PREFIX}/binary_sensor/{node}/online/config", dict(
                common, name="Online", unique_id=f"{node}_online",
                device_class="connectivity",
                value_template="{{ 'ON' if value_json.online else 'OFF' }}"))
            yield (f"{DISCOVERY_PREFIX}/sensor/{node}/role/config", dict(
                common, name="Network role", unique_id=f"{node}_role",
                entity_category="diagnostic",
                value_template="{{ value_json.role }}"))
            yield (f"{DISCOVERY_PREFIX}/sensor/{node}/peers/config", dict(
                common, name="Linked peers", unique_id=f"{node}_peers",
                state_class="measurement", entity_category="diagnostic",
                value_template="{{ value_json.peer_count }}"))
            yield (f"{DISCOVERY_PREFIX}/sensor/{node}/last_update/config", dict(
                common, name="Last update", unique_id=f"{node}_last_update",
                device_class="timestamp", entity_category="diagnostic",
                value_template="{{ value_json.updated }}"))
            yield (f"{DISCOVERY_PREFIX}/sensor/{node}/network_id/config", dict(
                common, name="Network ID", unique_id=f"{node}_network_id",
                entity_category="diagnostic",
                value_template="{{ value_json.network_id }}"))
            yield (f"{DISCOVERY_PREFIX}/sensor/{node}/coordinator/config", dict(
                common, name="Network coordinator", unique_id=f"{node}_coordinator",
                entity_category="diagnostic",
                value_template="{{ value_json.coordinator }}"))
            yield (f"{DISCOVERY_PREFIX}/sensor/{node}/firmware/config", dict(
                common, name="Firmware identifier", unique_id=f"{node}_firmware",
                entity_category="diagnostic",
                value_template="{{ value_json.firmware }}"))
            yield (f"{DISCOVERY_PREFIX}/sensor/{node}/other_networks/config", dict(
                common, name="Other networks heard", unique_id=f"{node}_other_networks",
                state_class="measurement",
                value_template="{{ value_json.other_networks }}"))
            for b in self.adapters:
                if b["mac"] == a["mac"] or b.get("network") != a.get("network"):
                    continue
                peer = mac_nc(b["mac"])
                link = "{{ value_json.links.get('%s', {}).get('%s') }}"
                yield (f"{DISCOVERY_PREFIX}/sensor/{node}/rate_to_{peer}/config", dict(
                    common, name=f"PHY rate to {b['name']}",
                    unique_id=f"{node}_rate_to_{peer}",
                    unit_of_measurement="Mbit/s", device_class="data_rate",
                    state_class="measurement", suggested_display_precision=0,
                    value_template=link % (b["mac"], "tx")))
                yield (f"{DISCOVERY_PREFIX}/sensor/{node}/rate_from_{peer}/config", dict(
                    common, name=f"PHY rate from {b['name']}",
                    unique_id=f"{node}_rate_from_{peer}",
                    unit_of_measurement="Mbit/s", device_class="data_rate",
                    state_class="measurement", suggested_display_precision=0,
                    value_template=link % (b["mac"], "rx")))
                # Upper edge of the 5 dB band the adapter reports (0 = strongest).
                yield (f"{DISCOVERY_PREFIX}/sensor/{node}/signal_from_{peer}/config", dict(
                    common, name=f"Signal from {b['name']}",
                    unique_id=f"{node}_signal_from_{peer}",
                    unit_of_measurement="dB", device_class="signal_strength",
                    state_class="measurement", entity_category="diagnostic",
                    value_template=link % (b["mac"], "signal")))

    def publish_discovery(self):
        n = 0
        for topic, payload in self.discovery_messages():
            self.publish(topic, json.dumps(payload))
            n += 1
        log.info("published %d discovery entities", n)

    def on_connected(self):
        self.publish(BRIDGE_STATUS, "online")
        self.publish_discovery()

    def shutdown(self):
        self.publish(BRIDGE_STATUS, "offline")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
def make_client(host, port, user, password, monitor_ref):
    import paho.mqtt.client as mqtt
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="powerline-monitor")
    except AttributeError:  # paho 1.x
        client = mqtt.Client(client_id="powerline-monitor")
    if user:
        client.username_pw_set(user, password)
    client.will_set(BRIDGE_STATUS, "offline", qos=1, retain=True)

    def on_connect(c, userdata, flags, *args):
        log.info("MQTT connected to %s:%s", host, port)
        c.subscribe(f"{DISCOVERY_PREFIX}/status")  # HA birth message
        monitor_ref["m"].on_connected()

    def on_message(c, userdata, msg):
        if msg.payload == b"online":  # Home Assistant (re)started
            monitor_ref["m"].publish_discovery()

    client.on_connect = on_connect
    client.on_message = on_message
    return client


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    iface = os.environ.get("PLC_IFACE", "br0")
    interval = int(os.environ.get("POLL_INTERVAL", "60"))
    timeout_ms = int(os.environ.get("PLA_TIMEOUT_MS", "2000"))
    host = os.environ["MQTT_HOST"]
    port = int(os.environ.get("MQTT_PORT", "1883"))
    with open(os.environ.get("ADAPTERS_FILE", "/config/adapters.json")) as f:
        adapters = json.load(f)["adapters"]

    ref = {}
    client = make_client(host, port, os.environ.get("MQTT_USER"),
                         os.environ.get("MQTT_PASSWORD"), ref)
    monitor = Monitor(adapters, make_runner(iface, timeout_ms), client)
    ref["m"] = monitor

    while True:  # wait for the broker rather than crash-looping
        try:
            client.connect(host, port, keepalive=60)
            break
        except OSError as e:
            log.error("cannot reach MQTT broker %s:%s (%s); retrying in 10s", host, port, e)
            time.sleep(10)
    client.loop_start()

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    log.info("polling %d adapters on %s every %ss", len(adapters), iface, interval)
    while not stop.is_set():
        started = time.monotonic()
        try:
            monitor.poll_all()
        except Exception:
            log.exception("poll cycle failed")
        stop.wait(max(1, interval - (time.monotonic() - started)))

    monitor.shutdown()
    client.loop_stop()
    client.disconnect()


if __name__ == "__main__":
    main()
