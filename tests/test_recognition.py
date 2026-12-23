"""Known devices must stay known: whole scans against a real database, with only the network faked."""
import asyncio
from types import SimpleNamespace

import pytest

import netsniffer.engine as engine_mod
from netsniffer.db import Database
from netsniffer.engine import Engine
from netsniffer.hub import Hub
from netsniffer.notify import Notifier

GW, ME = "8c:86:dd:81:07:74", "d4:ab:61:09:d3:1e"
OLD, NEW = "9e:7f:c7:02:c2:93", "1a:31:fa:e6:4c:6e"
T0 = 1_800_000_000.0


class Lan:
    """A fake network with its own clock. `hosts` maps ip → (mac, mDNS host name or None)."""

    def __init__(self, tmp_path, monkeypatch):
        self.now, self.during, self.alerts = T0, None, []
        self.hosts = {"192.168.68.1": (GW, "router"), "192.168.68.10": (ME, "LegionPC")}
        self.db = Database(tmp_path / "t.db")
        self.eng = Engine(self.db, Hub(), self)
        net = {"ip": "192.168.68.10", "mac": ME, "gateway": "192.168.68.1", "cidr": "192.168.68.0/24"}

        async def noop(*_a, **_k):
            return {}

        async def refresh(public=True):
            self.eng.net = dict(net)

        async def table():
            return {ip: {"mac": mac, "state": "reachable"} for ip, (mac, _) in self.hosts.items()}

        async def enrich(ips, *_a):
            if self.during:
                self.during()
            return {ip: {"mdns_host": self.hosts[ip][1]} for ip in ips}

        monkeypatch.setattr(engine_mod, "time", SimpleNamespace(time=lambda: self.now))
        monkeypatch.setattr(engine_mod.asyncio, "sleep", noop)
        monkeypatch.setattr(engine_mod, "scan_targets", lambda _net: list(self.hosts))
        monkeypatch.setattr(engine_mod.arp, "poke", noop)
        monkeypatch.setattr(engine_mod.arp, "neighbor_table", table)
        monkeypatch.setattr(engine_mod.names, "ssdp_discover", noop)
        monkeypatch.setattr(engine_mod.names, "wsd_discover", noop)
        self.eng.refresh_network, self.eng._enrich = refresh, enrich

    async def alert(self, kind, severity="info", device_id=None, params=None, **_k):
        self.alerts.append((kind, device_id))
        self.db.add_event(kind, severity, device_id, params)

    def scan(self, after=0.0, watching=True, full=True):
        """Scan `after` seconds later; the monitor only leaves samples while the app is running."""
        if watching:
            for i in range(int(after // 60)):
                self.db.add_sample(self.now + 60 * (i + 1), 5.0, True, True, True)
        self.now += after
        self.alerts.clear()
        res = asyncio.run(self.eng.scan(full=full))
        assert "error" not in res, res
        return res

    def phone(self, mac, name="iPhone", ip="192.168.68.50"):
        self.hosts = {k: v for k, v in self.hosts.items() if v[0] not in (OLD, NEW)}
        if mac:
            self.hosts[ip] = (mac, name)

    def trust_phone(self):
        self.phone(OLD)
        self.scan()
        self.db.update_device(OLD, trusted=True, name="iPhone Diego")
        self.scan(60)


@pytest.fixture
def lan(tmp_path, monkeypatch):
    lan = Lan(tmp_path, monkeypatch)
    yield lan
    lan.db.conn.close()


def assert_recognised(lan):
    d = lan.db.device(OLD)
    assert d["mac"] == NEW and d["trusted"] and d["name"] == "iPhone Diego" and d["online"]
    assert OLD in d["extra"]["aliases"] and lan.db.device(NEW) is None


def assert_separate(lan):
    assert lan.db.device(NEW) and not lan.db.device(NEW)["trusted"] and lan.db.device(OLD)["mac"] == OLD


def test_trusting_a_device_during_a_scan_is_not_undone(lan):
    lan.phone(OLD)
    lan.scan()
    lan.during = lambda: lan.db.update_device(OLD, trusted=True, name="iPhone Diego", favorite=True)
    lan.scan(60)
    d = lan.db.device(OLD)
    assert d["trusted"] and d["favorite"] and d["name"] == "iPhone Diego"


def test_new_mac_after_the_computer_was_off_overnight(lan):
    lan.trust_phone()
    lan.phone(NEW, ip="192.168.68.51")
    lan.scan(7 * 3600, watching=False)
    assert_recognised(lan)
    assert not [a for a in lan.alerts if a[0] in ("device_new", "device_unknown_online")]


def test_same_gap_while_watching_is_not_enough(lan):
    lan.trust_phone()
    lan.phone(None)
    lan.scan(60)
    lan.phone(NEW)
    lan.scan(7 * 3600)
    assert_separate(lan)


def test_long_absence_is_not_enough(lan):
    lan.trust_phone()
    lan.phone(NEW)
    lan.scan(5 * 86400, watching=False)
    assert_separate(lan)


def test_name_learned_after_the_first_sighting(lan):
    lan.trust_phone()
    lan.phone(NEW, name=None, ip="192.168.68.54")
    lan.scan(100)
    assert ("device_new", NEW) in lan.alerts  # nothing to go on yet: a warning is right
    lan.db.save_rule({"name": "night", "devices": [NEW]})
    lan.phone(NEW, ip="192.168.68.54")
    lan.scan(10 * 3600)
    assert_recognised(lan)
    assert lan.db.rules()[0]["devices"] == [OLD]
    assert {"device_new", "device_mac_changed"} <= {e["kind"] for e in lan.db.events(device_id=OLD)}
    lan.scan(60)
    assert not lan.alerts and lan.db.device(NEW) is None


def test_late_name_never_joins_devices_seen_together(lan):
    lan.trust_phone()
    lan.hosts["192.168.68.54"] = (NEW, None)
    lan.scan(60)
    lan.scan(600)
    lan.hosts = {k: v for k, v in lan.hosts.items() if v[0] != OLD}
    lan.hosts["192.168.68.54"] = (NEW, "iPhone")
    lan.scan(60)
    assert_separate(lan)


def test_late_name_leaves_devices_the_user_edited(lan):
    lan.trust_phone()
    lan.phone(NEW, name=None)
    lan.scan(100)
    lan.db.update_device(NEW, name="iPhone de una visita")
    lan.phone(NEW)
    lan.scan(3600)
    assert_separate(lan)


def test_old_duplicates_do_not_block_recognition(lan):
    stale = "2a:00:00:00:00:01"
    lan.hosts["192.168.68.77"] = (stale, "iPhone")
    lan.scan()
    del lan.hosts["192.168.68.77"]
    lan.scan(86400 * 3)
    lan.trust_phone()
    lan.phone(NEW)
    lan.scan(100)
    assert_recognised(lan)


def test_several_alerts_in_a_row(tmp_path, monkeypatch):
    """dispatch() used to raise on the first notification, which aborted the scan that sent it."""
    db, sent = Database(tmp_path / "t.db"), []
    notifier = Notifier(db, Hub(), desktop=False)

    async def push(_s, title, _body, _severity):
        sent.append(title)

    monkeypatch.setattr(notifier, "_send_push", push)

    async def run():
        for name in ("A", "B"):
            await notifier.alert("device_new", "warning", None, {"name": name, "ip": "1", "vendor": "", "mac": ""})
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert len(sent) == 2
    db.conn.close()
