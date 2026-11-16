import json
import os
import sys
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import powerline_monitor as pm  # noqa: E402


def fx(name):
    with open(os.path.join(HERE, "fixtures", name)) as f:
        return f.read()


class FakeClient:
    def __init__(self):
        self.sent = {}

    def publish(self, topic, payload, qos=0, retain=False):
        assert retain, f"{topic} should be retained"
        self.sent[topic] = payload


KITCHEN, LIVING = "98:48:27:bf:06:1f", "98:48:27:bf:09:a8"
GARAGE, BEEHUT = "6c:4c:bc:78:3c:b7", "6c:4c:bc:78:37:04"


def adapters():
    with open(os.path.join(HERE, "..", "config", "adapters.json")) as f:
        return json.load(f)["adapters"]


class ParserTests(unittest.TestCase):
    def test_stats_real_output(self):
        self.assertEqual(pm.parse_stats(fx("stats_kitchen.txt")),
                         [{"peer": LIVING, "tx": 107, "rx": 55}])

    def test_stats_empty_or_garbage(self):
        self.assertEqual(pm.parse_stats(""), [])
        self.assertEqual(pm.parse_stats(None), [])
        self.assertEqual(pm.parse_stats("Number of stations: 0\n"), [])

    def test_networks_joined(self):
        n = pm.parse_networks(fx("netinfo_kitchen.txt"))
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0]["status"], "JOINED")
        self.assertEqual(n[0]["station role"], "STA")
        self.assertTrue(n[0]["nid"].startswith("0a9f62642101cc"))

    def test_networks_not_joined(self):
        n = pm.parse_networks(fx("netinfo_unjoined.txt"))
        self.assertEqual(n[0]["status"], "NOT_JOINED_NO_NMK")


class MonitorTests(unittest.TestCase):
    def make(self, responses):
        calls = []

        def runner(mac, cmd):
            calls.append((mac, cmd))
            return responses.get((mac, cmd))
        return pm.Monitor(adapters(), runner, FakeClient()), calls

    def test_online_adapter_state(self):
        m, _ = self.make({(KITCHEN, "get-network-info"): fx("netinfo_kitchen.txt"),
                          (KITCHEN, "get-network-stats"): fx("stats_kitchen.txt")})
        s = m.poll(m.by_mac[KITCHEN])
        self.assertTrue(s["online"])
        self.assertEqual(s["role"], "STA")
        self.assertEqual(s["network_id"], "0a9f62642101cc")
        self.assertEqual(s["links"], {LIVING: {"tx": 107, "rx": 55}})
        self.assertEqual(s["peer_count"], 1)

    def test_unreachable_adapter_is_offline_and_skips_stats(self):
        m, calls = self.make({})
        s = m.poll(m.by_mac[BEEHUT])
        self.assertFalse(s["online"])
        self.assertEqual(s["links"], {})
        self.assertEqual(calls, [(BEEHUT, "get-network-info")])

    def test_not_joined_counts_as_offline(self):
        m, _ = self.make({(KITCHEN, "get-network-info"): fx("netinfo_unjoined.txt")})
        self.assertFalse(m.poll(m.by_mac[KITCHEN])["online"])

    def test_stats_failure_keeps_adapter_online_with_no_links(self):
        m, _ = self.make({(KITCHEN, "get-network-info"): fx("netinfo_kitchen.txt")})
        s = m.poll(m.by_mac[KITCHEN])
        self.assertTrue(s["online"])
        self.assertEqual(s["links"], {})

    def test_poll_all_publishes_retained_state_per_adapter(self):
        m, _ = self.make({(KITCHEN, "get-network-info"): fx("netinfo_kitchen.txt"),
                          (KITCHEN, "get-network-stats"): fx("stats_kitchen.txt")})
        m.poll_all()
        topics = set(m.client.sent)
        self.assertEqual(len(topics), 4)
        k = json.loads(m.client.sent["powerline/9848 27bf061f".replace(" ", "")  + "/state"])
        self.assertTrue(k["online"])
        g = json.loads(m.client.sent["powerline/6c4cbc783cb7/state"])
        self.assertFalse(g["online"])


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.m = pm.Monitor(adapters(), lambda *_: None, FakeClient())
        self.msgs = list(self.m.discovery_messages())

    def test_unique_ids_and_topics(self):
        ids = [p["unique_id"] for _, p in self.msgs]
        self.assertEqual(len(ids), len(set(ids)))
        topics = [t for t, _ in self.msgs]
        self.assertEqual(len(topics), len(set(topics)))
        # 4 adapters x (online, role, peers) + 4 directed links (2 per network)
        self.assertEqual(len(self.msgs), 4 * 3 + 4)

    def test_links_only_within_a_network(self):
        names = {p["unique_id"] for _, p in self.msgs if "rate_to" in p["unique_id"]}
        self.assertIn("powerline_9848 27bf061f_rate_to_984827bf09a8".replace(" ", ""), names)
        self.assertNotIn("powerline_984827bf061f_rate_to_6c4cbc783cb7", names)

    def test_payloads_json_serialisable_with_required_keys(self):
        for t, p in self.msgs:
            json.dumps(p)
            for k in ("unique_id", "state_topic", "device", "value_template", "name"):
                self.assertIn(k, p, t)

    def test_value_templates_render(self):
        try:
            import jinja2
        except ImportError:
            self.skipTest("jinja2 not installed")
        state = {"online": True, "role": "STA", "peer_count": 1,
                 "links": {LIVING: {"tx": 107, "rx": 55}}}
        env = jinja2.Environment()
        out = {}
        for _, p in self.msgs:
            out[p["unique_id"]] = env.from_string(p["value_template"]).render(value_json=state)
        self.assertEqual(out["powerline_984827bf061f_online"], "ON")
        self.assertEqual(out["powerline_984827bf061f_role"], "STA")
        self.assertEqual(out["powerline_984827bf061f_rate_to_984827bf09a8"], "107")
        # missing peer data renders "None", which HA's MQTT sensor treats as unknown
        state["links"] = {}
        t = [p for _, p in self.msgs if p["unique_id"] == "powerline_984827bf061f_rate_to_984827bf09a8"][0]
        self.assertEqual(env.from_string(t["value_template"]).render(value_json=state), "None")


if __name__ == "__main__":
    unittest.main()
