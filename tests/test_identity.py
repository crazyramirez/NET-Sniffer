"""Device identity: MAC aliases, private-MAC rotation and manual merge."""
import time
from types import SimpleNamespace

import pytest

from netsniffer.engine import Engine, id_map, norm_name

NOW = 1_800_000_000.0
NET = "aa:aa:aa:00:00:01"


def dev(mac, host=None, model=None, ago=60, net=NET, randomized=True, **kw):
    return {"id": mac, "mac": mac, "hostname": host, "model": model, "randomized": randomized,
            "last_seen": NOW - ago, "first_seen": NOW - 86400, "extra": {"net": net}, **kw}


def test_norm_name():
    assert norm_name("iPad-Diego-Ramirez-4") == norm_name("iPad Diego Ramirez (4)") == "ipad diego ramirez"
    assert norm_name("pcspi [d8:3a:dd:48:b8:2f]") == "pcspi"
    assert norm_name("") is None and norm_name(None) is None


def test_id_map_resolves_aliases():
    d = dev("1a:31:fa:e6:4c:6e")
    d["extra"]["aliases"] = ["9e:7f:c7:02:c2:93"]
    m = id_map({d["id"]: d})
    assert m["9e:7f:c7:02:c2:93"] == m["1a:31:fa:e6:4c:6e"] == d["id"]


def match(rec, *known, taken=()):
    eng = Engine.__new__(Engine)
    eng.db = SimpleNamespace(watched=lambda since, until: until - since)  # the app never stopped running
    return eng._rotation_match(rec, {d["id"]: d for d in known}, set(taken), NET, NOW)


def test_rotation_distinctive_name():
    old = dev("9e:7f:c7:02:c2:93", "iPhone-de-Diego", ago=86400 * 3)
    other = dev("2a:00:00:00:00:01", "Pixel-Ana")
    new = dev("1a:31:fa:e6:4c:6e", "iPhone de Diego", ago=0)
    assert match(new, old, other) is old
    # already claimed in this scan, different network, or a fixed-MAC device: never merged
    assert match(new, old, taken={old["id"]}) is None
    assert match(new, dev("9e:7f:c7:02:c2:93", "iPhone-de-Diego", net="bb:bb:bb:00:00:01")) is None
    assert match(new, dev("9e:7f:c7:02:c2:93", "iPhone-de-Diego", randomized=False)) is None


def test_rotation_generic_name_needs_recent_and_unique():
    new = dev("1a:31:fa:e6:4c:6e", "iPhone", ago=0)
    recent = dev("9e:7f:c7:02:c2:93", "iPhone", ago=600)
    assert match(new, recent) is recent
    assert match(new, dev("9e:7f:c7:02:c2:93", "iPhone", ago=7200)) is None
    assert match(new, recent, dev("2a:00:00:00:00:02", "iPhone", ago=300)) is None
    assert match(dev("1a:31:fa:e6:4c:6e", ago=0), recent) is None  # nothing to go on


def test_rotation_ambiguous_strong_names():
    new = dev("1a:31:fa:e6:4c:6e", "Diego", ago=0)
    assert match(new, dev("9e:00:00:00:00:01", "Diego"), dev("9e:00:00:00:00:02", "Diego")) is None


def test_absorb_keeps_user_fields():
    known = dev("9e:7f:c7:02:c2:93", "iPhone-de-Diego", name="Móvil Diego", trusted=True, type="phone",
                type_locked=True, notes="mine")
    fresh = dev("1a:31:fa:e6:4c:6e", "iPhone-de-Diego", ago=0, type="unknown", trusted=False, name=None)
    rec = Engine._absorb(known, fresh)
    assert rec["id"] == known["id"] and rec["mac"] == fresh["mac"]
    assert rec["name"] == "Móvil Diego" and rec["trusted"] and rec["type"] == "phone" and rec["notes"] == "mine"
    assert rec["extra"]["aliases"] == ["9e:7f:c7:02:c2:93"]
    assert rec["last_seen"] == NOW


def test_manual_merge(tmp_path, monkeypatch):
    monkeypatch.setenv("NETSNIFFER_DATA", str(tmp_path))
    from netsniffer.db import Database
    db = Database(tmp_path / "t.db")
    keep = dev("cc:5e:f8:00:00:01", "VISENIPC2", randomized=False, name="Oficina", trusted=True, online=False,
               ago=3600, ip="192.168.0.20")
    other = dev("60:ff:9e:00:00:02", "ViseniPC", randomized=False, favorite=True, online=True, ago=0,
                ip="192.168.0.21")
    keep["first_seen"], other["first_seen"] = NOW - 100, NOW - 999
    for d in (keep, other):
        db.upsert_device(d)
    db.add_event("device_new", "info", other["id"], {})
    eng = Engine.__new__(Engine)
    eng.db = db
    rec = eng.merge(keep["id"], other["id"])
    assert db.device(other["id"]) is None
    got = db.device(keep["id"])
    assert got["mac"] == other["mac"] and got["ip"] == "192.168.0.21" and got["online"]
    assert got["name"] == "Oficina" and got["trusted"] and got["favorite"] and got["first_seen"] == NOW - 999
    assert got["extra"]["aliases"] == [keep["mac"]]
    assert id_map({got["id"]: got})[other["mac"]] == keep["id"]
    assert all(e["device_id"] == keep["id"] for e in db.events(device_id=keep["id"]))
    assert {e["kind"] for e in db.events(device_id=keep["id"])} >= {"device_new", "device_merged"}
    assert rec["id"] == keep["id"]
    with pytest.raises(ValueError):
        eng.merge(keep["id"], keep["id"])
    db.conn.close()
