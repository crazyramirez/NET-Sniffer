"""Discovery engine: full & light scans, enrichment, history merge, intruder detection."""
from __future__ import annotations

import asyncio
import logging
import platform
import re
import time

import psutil

from . import demo
from .db import Database
from .hub import Hub
from .net import arp, names, oui
from .net.classify import classify, display_name
from .net.interfaces import network_info, public_info, scan_targets
from .net.ports import scan_host
from .net.utils import is_local_ip, is_randomized_mac
from .notify import Notifier

log = logging.getLogger("netsniffer.engine")

CLASSIFY_PORTS = [22, 23, 80, 135, 139, 443, 445, 515, 548, 554, 631, 1400, 3389, 5000, 5555, 7000, 8008, 8009,
                  8080, 8554, 9100, 32400, 34567, 37777, 62078]
LOCAL_SUFFIX = re.compile(r"\.(lan|home|local|localdomain|fritz\.box|home\.arpa|router|domain|station|gateway|"
                          r"totolink|tplinkdeco)\.?$", re.I)
# Bumped when enrichment data stored before it may be wrong. Rev 2: mDNS/SSDP/WSD used to be cached per IP,
# so a device could inherit the names/model of whoever held its address before.
ENRICH_REV = 2
IP_CACHED_KEYS = ("mdns_name", "mdns_host", "mdns_txt", "ssdp", "wsd")

# Private-address rotation (iOS 18 "Rotating", Android "non-persistent", Windows random hardware addresses):
# the same phone shows up with a new random MAC. A distinctive name shared with exactly one vanished private-MAC
# device is enough to recognise it; a generic one ("iPhone") only if the old address disappeared moments before,
# not counting the time the app wasn't running: phones rotate overnight, while the computer is off.
GENERIC_NAME = re.compile(
    r"^(iphone|ipad|ipod|apple watch|watch|macbook( air| pro)?|imac|mac|android|phone|mobile|tablet|"
    r"(galaxy|samsung|pixel|redmi|xiaomi|poco|oneplus|huawei|honor|oppo|vivo|realme|moto|motorola|nokia)\b.*)$")
ROTATION_WEAK_WINDOW = 3600
ROTATION_MAX_UNWATCHED = 86400
ROTATION_OVERLAP = 180  # the old address may linger in the ARP table for a scan or two
ROTATION_SETTLE = 600  # keep trying this long after the first sighting, then the device is its own
ROTATION_MAX_AGE = 30 * 86400
USER_FIELDS = ("id", "name", "trusted", "favorite", "blocked", "notes", "first_seen", "type_locked", "ports",
               "ports_scanned")


def norm_name(value) -> str | None:
    """'iPad-Diego-Ramirez-4' / 'iPad Diego Ramirez (4)' / 'pcspi [d8:3a:…]' → comparable names."""
    if not value:
        return None
    s = str(value).strip().lower()
    s = re.sub(r"\s*\[[0-9a-f:]{17}\]$", "", s)
    s = LOCAL_SUFFIX.sub("", s)
    s = re.sub(r"[-_.\s]+", " ", s)
    s = re.sub(r"\s*\(\d+\)$|\s+\d+$", "", s).strip()
    return s or None


def identity(rec: dict) -> tuple[set[str], str | None]:
    ex = rec.get("extra") or {}
    found = {n for n in map(norm_name, (ex.get("mdns_name"), ex.get("mdns_host"), ex.get("netbios"),
                                        ex.get("rdns"), rec.get("hostname"))) if n}
    return found, rec.get("model") or None


def id_map(existing: dict) -> dict[str, str]:
    """Every MAC a known device has used (current + aliases) → its stable id."""
    m: dict[str, str] = {}
    for did, d in existing.items():
        for alias in (d.get("extra") or {}).get("aliases") or []:
            m[alias] = did
        if d.get("mac"):
            m[d["mac"]] = did
    m.update({did: did for did in existing})
    return m


class Engine:
    def __init__(self, db: Database, hub: Hub, notifier: Notifier) -> None:
        self.db, self.hub, self.notifier = db, hub, notifier
        self.mdns = names.MdnsBrowser()
        self.net: dict = {}
        self.ssdp: dict[str, dict] = {}
        self.wsd: dict[str, dict] = {}
        self.ip_owner: dict[str, tuple[str, float]] = {}  # ip -> (mac, last time seen at that ip)
        self.net_id: str | None = None  # current network = gateway MAC; devices are listed per network
        self.lock = asyncio.Lock()
        self.state: dict = {"running": False, "kind": None, "phase": None, "progress": 0, "last": None,
                            "last_full": None, "found": 0, "duration": None}

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if demo.ENABLED:
            demo.seed(self.db)
        self.net_id = self.db.get_setting("last_net_id")
        for d in sorted(self.db.devices(), key=lambda d: d.get("last_seen") or 0):
            if d.get("ip") and d.get("mac"):
                self.ip_owner[d["ip"]] = (d["mac"], d.get("last_seen") or 0)
        await self.mdns.start()
        await self.refresh_network(public=False)

    async def stop(self) -> None:
        await self.mdns.stop()

    async def refresh_network(self, public: bool = True) -> dict:
        if demo.ENABLED:
            self.net = dict(demo.NETWORK)
            await self.hub.broadcast("network", self.net)
            return self.net
        info = await asyncio.to_thread(network_info)
        if public and self.db.get_setting("public_ip_lookup", True):
            info["public"] = await public_info()
        elif self.net.get("public"):
            info["public"] = self.net["public"]
        info["net_id"] = self.net_id
        gw_ssdp = self.ssdp.get(info.get("gateway") or "")
        info["upnp_igd"] = bool(gw_ssdp and gw_ssdp.get("igd"))
        info["router_model"] = (gw_ssdp or {}).get("model")
        info["router_vendor"] = (gw_ssdp or {}).get("manufacturer")
        self.net = info
        await self.hub.broadcast("network", info)
        return info

    async def _phase(self, phase: str, pct: int) -> None:
        self.state.update(phase=phase, progress=pct)
        await self.hub.broadcast("scan", self.state)

    # ------------------------------------------------------------------ scanning
    async def scan(self, full: bool = True, deep: bool = False) -> dict:
        if demo.ENABLED:
            return await self._demo_scan()
        if self.lock.locked():
            return self.state
        async with self.lock:
            t0 = time.time()
            self.state.update(running=True, kind="full" if full else "light", phase="network", progress=2)
            await self.hub.broadcast("scan", self.state)
            try:
                if full or not self.net:
                    await self.refresh_network(public=full)
                targets = scan_targets(self.net)
                if not targets:
                    raise RuntimeError("no_network")
                await self._phase("discover", 8)
                lan_denied = arp.lan_access_denied(self.net.get("gateway"))
                if lan_denied:
                    log.warning("local network access denied by the OS (macOS Local Network privacy)")
                side = []
                if full:
                    side = [asyncio.create_task(names.ssdp_discover()), asyncio.create_task(names.wsd_discover())]
                await arp.poke(targets)
                await self._phase("discover", 22)
                await asyncio.sleep(1.8)
                await arp.poke(targets)
                await self._phase("discover", 38)
                await asyncio.sleep(1.6 if full else 1.2)
                table = await arp.neighbor_table()
                target_set = set(targets)
                alive = {ip: e["mac"] for ip, e in table.items()
                         if ip in target_set and arp.is_fresh(e) and is_local_ip(ip)}
                if self.net.get("ip") and self.net.get("mac"):
                    alive[self.net["ip"]] = self.net["mac"]
                self.state["found"] = len(alive)  # live count for the scan animation
                self._forget_reassigned(alive)
                await self._phase("identify", 50)
                if side:
                    ssdp, wsd = await asyncio.gather(*side, return_exceptions=True)
                    if isinstance(ssdp, dict):
                        self.ssdp.update(ssdp)
                    if isinstance(wsd, dict):
                        self.wsd.update(wsd)
                    gw = self.ssdp.get(self.net.get("gateway") or "")
                    if gw:
                        self.net.update(upnp_igd=bool(gw.get("igd")), router_model=gw.get("model"),
                                        router_vendor=gw.get("manufacturer"))
                existing = {d["id"]: d for d in self.db.devices()}
                ids = id_map(existing)
                enrich_ips = list(alive) if full else [
                    ip for ip, mac in alive.items()
                    if ids.get(mac) not in existing or (existing[ids[mac]].get("extra") or {}).get("rev") != ENRICH_REV]
                enrich = await self._enrich(enrich_ips, existing, alive, deep) if enrich_ips else {}
                await self._phase("merge", 92)
                summary = await self._merge(alive, enrich)
                self.state.update(last=time.time(), found=len(alive), duration=round(time.time() - t0, 1))
                if full:
                    self.state["last_full"] = time.time()
                if lan_denied:
                    await self.hub.broadcast("scan_error", {"error": "local_network_denied"})
                return summary
            except Exception as exc:  # noqa: BLE001
                log.exception("scan failed")
                await self.hub.broadcast("scan_error", {"error": str(exc)})
                return {"error": str(exc)}
            finally:
                self.state.update(running=False, phase=None, progress=100)
                await self.hub.broadcast("scan", self.state)
                await self.hub.broadcast("devices", self.devices())

    def _forget_reassigned(self, alive: dict[str, str]) -> None:
        """Devices are keyed by MAC, but SSDP/WSD/mDNS answers arrive per IP. When DHCP hands an address
        to another device, drop what those caches learned about its previous holder so it isn't inherited."""
        now = time.time()
        for ip, mac in alive.items():
            prev = self.ip_owner.get(ip)
            if prev and prev[0] != mac:
                log.info("ip %s moved from %s to %s", ip, prev[0], mac)
                self.ssdp.pop(ip, None)
                self.wsd.pop(ip, None)
                self.mdns.forget(ip, before=prev[1])
            self.ip_owner[ip] = (mac, now)

    async def _enrich(self, ips: list[str], existing: dict, alive: dict, deep: bool) -> dict[str, dict]:
        nb, md, rd = await asyncio.gather(names.netbios_names(ips), names.mdns_hostnames(ips),
                                          names.reverse_dns(ips))
        await self._phase("identify", 70)
        now = time.time()
        need_ports = []
        ids = id_map(existing)
        for ip in ips:
            old = existing.get(ids.get(alive.get(ip) or "", ""))
            last = ((old or {}).get("extra") or {}).get("hint_ts", 0)
            if deep or not old or now - last > 7 * 86400:
                need_ports.append(ip)
        hints: dict[str, list[int]] = {}
        sem = asyncio.Semaphore(24)

        async def light(ip: str) -> None:
            async with sem:
                try:
                    res = await scan_host(ip, ports=CLASSIFY_PORTS, timeout=0.7, banners=False, concurrency=25)
                    hints[ip] = [p["port"] for p in res]
                except Exception:  # noqa: BLE001
                    pass

        await asyncio.gather(*(light(ip) for ip in need_ports))
        out = {}
        for ip in ips:
            out[ip] = {"netbios": nb.get(ip), "mdns_host": md.get(ip), "rdns": rd.get(ip),
                       "mdns": self.mdns.get(ip), "ssdp": self.ssdp.get(ip), "wsd": self.wsd.get(ip),
                       "open": hints.get(ip)}
        return out

    def _self_info(self) -> dict:
        battery = None
        try:
            battery = psutil.sensors_battery()
        except Exception:  # noqa: BLE001
            pass
        osname = {"Windows": "Windows", "Darwin": "macOS", "Linux": "Linux"}.get(platform.system(), platform.system())
        return {"type": "laptop" if battery else "desktop", "os": f"{osname} {platform.release()}".strip()}

    def _set_network(self, gw_mac: str | None) -> str | None:
        net_id = gw_mac or (f"cidr:{self.net['cidr']}" if self.net.get("cidr") else None)
        if net_id and net_id != self.net_id:
            self.net_id = net_id
            self.db.set_settings({"last_net_id": net_id})
        self.net["net_id"] = self.net_id
        return net_id

    @staticmethod
    def _unresolved(rec: dict) -> bool:
        """A private MAC that may still turn out to be a known device: nothing decided by us or by the user."""
        ex = rec.get("extra") or {}
        return bool(rec.get("randomized") and not rec.get("is_self") and ex.get("rev") == ENRICH_REV
                    and not ex.get("settled") and not ex.get("aliases")
                    and not any(rec.get(k) for k in ("name", "trusted", "favorite", "blocked", "notes", "type_locked")))

    def _just_vanished(self, d: dict, now: float) -> bool:
        last = d.get("last_seen") or 0
        if now - last <= ROTATION_WEAK_WINDOW:
            return True
        return now - last <= ROTATION_MAX_UNWATCHED and self.db.watched(last, now) <= ROTATION_WEAK_WINDOW

    def _rotation_match(self, rec: dict, existing: dict, taken: set[str], net_id: str | None,
                        now: float) -> dict | None:
        """The known device a private MAC first seen at `now` most likely belongs to, or None when unsure."""
        names_, model = identity(rec)
        if not names_ and not model:
            return None
        strong, weak = [], []
        for did, d in existing.items():
            if did in taken or not d.get("randomized") or d.get("is_self"):
                continue
            dnet = (d.get("extra") or {}).get("net")
            if dnet and net_id and dnet != net_id or now - (d.get("last_seen") or 0) > ROTATION_MAX_AGE:
                continue
            if (d.get("last_seen") or 0) > now + ROTATION_OVERLAP:
                continue  # both were on the network at once: two devices
            onames, omodel = identity(d)
            common = names_ & onames
            if any(not GENERIC_NAME.match(n) for n in common):
                strong.append(d)
            elif (common or (model and model == omodel)) and self._just_vanished(d, now):
                weak.append(d)
        if len(strong) == 1:
            return strong[0]
        return weak[0] if not strong and len(weak) == 1 else None

    async def _merge(self, alive: dict[str, str], enrich: dict[str, dict]) -> dict:
        now = time.time()
        # Read again, not reused from before the (slow) enrichment: whole rows are written back below, and that
        # would undo whatever the user changed meanwhile, such as marking a device as trusted.
        existing = {d["id"]: d for d in self.db.devices()}
        gw_ip = self.net.get("gateway")
        gw_mac = alive.get(gw_ip or "")
        gw_prefix = gw_mac[:8] if gw_mac else None
        net_id = self._set_network(gw_mac)
        ids = id_map(existing)
        self_mac = self.net.get("mac")
        self_id = ids.get(self_mac, self_mac) if self_mac else None
        taken = {ids.get(m, m) for m in alive.values()}  # known devices answering right now
        # A network seen for the first time (another router) is a new baseline, not a burst of intruders.
        known_net = any((d.get("extra") or {}).get("net") == net_id for d in existing.values()) or any(
            not (d.get("extra") or {}).get("net") and did in taken and did != self_id for did, d in existing.items())
        baseline = bool(existing) and (known_net or not net_id)
        seen: set[str] = set()
        new, online, offline = [], [], []
        ip_changes: list[tuple[dict, str]] = []
        rotated: list[tuple[dict, str]] = []

        for ip, mac in alive.items():
            did = ids.get(mac, mac)
            if did in seen:
                continue  # one device answering on two addresses/interfaces: keep the first
            old = existing.get(did)
            rec = dict(old) if old else {
                "id": did, "mac": mac, "first_seen": now, "name": None, "trusted": False, "favorite": False,
                "blocked": False, "notes": "", "services": [], "ports": [], "extra": {}, "type_locked": False,
            }
            extra = dict(rec.get("extra") or {})
            extra["miss"] = 0
            rec.update(ip=ip, mac=mac, last_seen=now, online=True, randomized=is_randomized_mac(mac),
                       is_gateway=(ip == gw_ip), is_self=(ip == self.net.get("ip")))
            if net_id:
                extra["net"] = net_id
            rec["vendor"] = oui.lookup(mac) or rec.get("vendor")
            e = enrich.get(ip)
            if e and extra.get("rev") != ENRICH_REV:
                for k in IP_CACHED_KEYS:
                    extra.pop(k, None)
                rec.update(services=[], model=None, hostname=None)
                extra["rev"] = ENRICH_REV
            if e:
                mdns = e.get("mdns") or {}
                ssdp = e.get("ssdp") or {}
                wsd = e.get("wsd") or {}
                if e.get("netbios"):
                    extra["netbios"] = e["netbios"]["name"]
                    extra["workgroup"] = e["netbios"].get("workgroup")
                if e.get("rdns"):
                    extra["rdns"] = LOCAL_SUFFIX.sub("", e["rdns"].rstrip("."))
                if mdns:
                    extra["mdns_name"] = names.mdns_friendly(mdns)
                    extra["mdns_host"] = mdns.get("host")
                    extra["mdns_txt"] = mdns.get("txt")
                    rec["services"] = sorted(set(rec.get("services") or []) | set(mdns.get("services", [])))
                if e.get("mdns_host"):
                    extra["mdns_host"] = e["mdns_host"]
                if ssdp:
                    extra["ssdp"] = {k: ssdp.get(k) for k in ("friendly_name", "manufacturer", "model",
                                                               "model_number", "device_type", "server",
                                                               "presentation_url", "igd")}
                if wsd:
                    extra["wsd"] = wsd
                if e.get("open") is not None:
                    extra["open_hint"] = e["open"]
                    extra["hint_ts"] = now
                rec["hostname"] = extra.get("mdns_host") or extra.get("netbios") or extra.get("rdns") \
                    or rec.get("hostname")
                rec["model"] = names.mdns_model(mdns) or (ssdp.get("model") if ssdp else None) or rec.get("model")
                if not rec["vendor"] and ssdp.get("manufacturer"):
                    rec["vendor"] = ssdp["manufacturer"]
            rec["extra"] = extra
            if rec["is_self"]:
                si = self._self_info()
                rec["hostname"] = self.net.get("hostname") or rec.get("hostname")
                rec["os"] = si["os"]
                if not rec.get("type_locked"):
                    rec["type"] = si["type"]
            elif not rec.get("type_locked"):
                ctx = {**rec, "mdns_name": extra.get("mdns_name"), "netbios": extra.get("netbios"),
                       "ssdp_name": (extra.get("ssdp") or {}).get("friendly_name"),
                       "ssdp_type": (extra.get("ssdp") or {}).get("device_type"),
                       "wsd": extra.get("wsd"), "open_hint": extra.get("open_hint")}
                rec["type"], guess = classify(ctx, gw_prefix)
                rec["os"] = guess or rec.get("os")
            if self._unresolved(rec):
                # also for devices already listed: a phone often shows up before it tells its name
                cand = self._rotation_match(rec, existing, taken | seen, net_id, rec["first_seen"])
                if cand:
                    if old:
                        self.db.reassign_device(did, cand["id"])
                        self.db.delete_device(did)
                        seen.add(did)
                    rec, old = self._absorb(cand, rec), {**cand, **({"online": old["online"], "ip": old["ip"]}
                                                                    if old else {})}
                    did = cand["id"]
                    rotated.append((rec, cand.get("mac") or did))
                    log.info("private MAC rotation: %s is now %s", cand.get("mac"), mac)
                elif any(identity(rec)) and now - rec["first_seen"] > ROTATION_SETTLE:
                    extra["settled"] = True
            seen.add(did)
            self.db.upsert_device(rec)
            if not old:
                new.append(rec)
            elif not old.get("online"):
                online.append(rec)
            if old and old.get("ip") != ip and old.get("ip"):
                ip_changes.append((rec, old["ip"]))

        for did, old in existing.items():
            if not old.get("online") or did in seen:
                continue
            if old.get("is_self"):
                if did != self_id:  # this computer on another interface/network: just a stale record
                    self.db.update_device(did, online=False, is_self=False)
                continue
            extra = dict(old.get("extra") or {})
            extra["miss"] = extra.get("miss", 0) + 1
            if extra["miss"] >= 2 or now - (old.get("last_seen") or 0) > 900:
                self.db.update_device(did, online=False, extra=extra)
                offline.append(old)
            else:
                self.db.update_device(did, extra=extra)

        for rec in new:
            nm = self._name(rec)
            params = {"name": nm, "ip": rec["ip"], "mac": rec.get("mac"), "vendor": rec.get("vendor") or ""}
            if baseline:
                await self.notifier.alert("device_new", "warning", rec["id"], params)
                if rec.get("type") == "camera":
                    await self.notifier.alert("camera_detected", "warning", rec["id"], params)
            else:
                self.db.add_event("device_first_seen", "info", rec["id"], params)
        s = self.db.settings()
        for rec in online:
            params = {"name": self._name(rec), "ip": rec["ip"], "vendor": rec.get("vendor") or ""}
            if not rec.get("trusted") and not rec.get("is_self"):
                # a device you haven't recognised is back on the network
                await self.notifier.alert("device_unknown_online", "warning", rec["id"], params)
            else:
                wanted = s.get("notify_device_online") or (rec.get("favorite") and s.get("notify_favorites", True))
                await self.notifier.alert("device_online", "info", rec["id"], params, notify=bool(wanted))
        for rec in offline:
            wanted = s.get("notify_device_offline") or (rec.get("favorite") and s.get("notify_favorites", True))
            await self.notifier.alert("device_offline", "info", rec["id"],
                                      {"name": self._name(rec), "ip": rec.get("ip")}, notify=bool(wanted))
        for rec, old_mac in rotated:
            self.db.add_event("device_mac_changed", "info", rec["id"],
                              {"name": self._name(rec), "old": old_mac, "new": rec["mac"]})
        for rec, old_ip in ip_changes:
            await self.notifier.alert("device_ip_changed", "info", rec["id"],
                                      {"old": old_ip, "new": rec["ip"], "name": self._name(rec)})
        return {"found": len(alive), "new": len(new), "online": len(online), "offline": len(offline)}

    @staticmethod
    def _absorb(known: dict, fresh: dict) -> dict:
        """`known` device now answers with `fresh`'s MAC: keep what the user set, take what was just observed."""
        rec = dict(known)
        rec.update({k: v for k, v in fresh.items() if k not in USER_FIELDS})
        if known.get("type_locked"):
            rec["type"] = known.get("type")
        extra = {**(known.get("extra") or {}), **(fresh.get("extra") or {})}
        aliases = set((known.get("extra") or {}).get("aliases") or []) | {known.get("mac"), known["id"]}
        extra["aliases"] = sorted(a for a in aliases if a and ":" in a and a != fresh["mac"])
        rec["extra"] = extra
        rec["services"] = sorted(set(known.get("services") or []) | set(fresh.get("services") or []))
        return rec

    def merge(self, keep_id: str, other_id: str) -> dict:
        """User says `other` is the same physical device as `keep`: one record, every MAC recognised."""
        keep, other = self.db.device(keep_id), self.db.device(other_id)
        if not keep or not other or keep_id == other_id:
            raise ValueError("device_not_found")
        live = keep if (keep.get("last_seen") or 0) >= (other.get("last_seen") or 0) else other
        rec = self._absorb(keep, {k: live.get(k) for k in ("ip", "mac", "randomized", "vendor", "online",
                                                            "last_seen", "is_self", "is_gateway")}
                           | {"extra": {**(other.get("extra") or {}), **(keep.get("extra") or {})}})
        aliases = set(rec["extra"]["aliases"]) | set((other.get("extra") or {}).get("aliases") or []) \
            | {other.get("mac"), other_id, keep.get("mac")}
        rec["extra"]["aliases"] = sorted(a for a in aliases if a and ":" in a and a != rec["mac"])
        rec.update(
            online=bool(keep.get("online") or other.get("online")),
            first_seen=min([x for x in (keep.get("first_seen"), other.get("first_seen")) if x] or [time.time()]),
            name=keep.get("name") or other.get("name"), hostname=keep.get("hostname") or other.get("hostname"),
            model=keep.get("model") or other.get("model"), trusted=bool(keep.get("trusted") or other.get("trusted")),
            favorite=bool(keep.get("favorite") or other.get("favorite")),
            blocked=bool(keep.get("blocked") or other.get("blocked")),
            notes="\n".join(n for n in (keep.get("notes"), other.get("notes")) if n),
            services=sorted(set(keep.get("services") or []) | set(other.get("services") or [])),
        )
        self.db.upsert_device(rec)
        self.db.reassign_device(other_id, keep_id)
        self.db.delete_device(other_id)
        self.db.add_event("device_merged", "info", keep_id, {"name": self._name(rec), "mac": other.get("mac")})
        return rec

    def on_current_net(self, d: dict) -> bool:
        dnet = (d.get("extra") or {}).get("net")
        return not self.net_id or not dnet or dnet == self.net_id or bool(d.get("is_self"))

    def other_count(self) -> int:
        return sum(1 for d in self.db.devices() if not self.on_current_net(d))

    @staticmethod
    def _name(rec: dict) -> str:
        ex = rec.get("extra") or {}
        return display_name({**rec, "mdns_name": ex.get("mdns_name"), "netbios": ex.get("netbios"),
                             "ssdp_name": (ex.get("ssdp") or {}).get("friendly_name")})

    # ------------------------------------------------------------------ views
    def devices(self, scope: str = "current") -> list[dict]:
        """Devices of the network we're on ('current'), of the other networks seen ('other'), or 'all'."""
        return [self.present(d) for d in self.db.devices()
                if scope == "all" or (scope == "other") != self.on_current_net(d)]

    def present(self, d: dict) -> dict:
        ex = d.get("extra") or {}
        d = dict(d)
        d["display_name"] = self._name(d)
        d["mdns_name"] = ex.get("mdns_name")
        d["netbios"] = ex.get("netbios")
        d["ssdp"] = ex.get("ssdp")
        d["open_hint"] = ex.get("open_hint") or []
        d["aliases"] = ex.get("aliases") or []
        d["net_id"] = ex.get("net")
        d.pop("extra", None)
        d["extra"] = {k: ex.get(k) for k in ("workgroup", "rdns", "mdns_host", "mdns_txt", "wsd", "hint_ts")
                      if ex.get(k)}
        return d

    # ------------------------------------------------------------------ background loops
    async def _demo_scan(self) -> dict:
        if self.lock.locked():
            return self.state
        async with self.lock:
            found = sum(1 for d in self.db.devices() if d["online"])
            self.state.update(running=True, kind="full", found=0)
            # same phases and pacing as a real scan, so the UI animation can be previewed
            for phase, pct, wait in (("network", 2, .6), ("discover", 8, 1.2), ("discover", 22, 1.2),
                                     ("discover", 38, 1.0), ("identify", 50, 1.2), ("identify", 70, 1.0),
                                     ("merge", 92, .6)):
                if phase == "identify":
                    self.state["found"] = found
                await self._phase(phase, pct)
                await asyncio.sleep(wait)
            now = time.time()
            for d in self.db.devices():
                if d["online"]:
                    self.db.update_device(d["id"], last_seen=now)
        self.state.update(running=False, phase=None, last=now, last_full=now, found=found, duration=6.8, progress=100)
        await self.hub.broadcast("scan", self.state)
        await self.hub.broadcast("devices", self.devices())
        return {"found": found, "new": 0, "online": 0, "offline": 0}

    async def auto_loop(self) -> None:
        await asyncio.sleep(2)
        await self.scan(full=True)
        if demo.ENABLED:
            return  # demo: only manual scans
        last_full = time.time()
        while True:
            await asyncio.sleep(30)
            s = self.db.settings()
            interval = max(1, int(s.get("scan_interval_min") or 15)) * 60
            if s.get("auto_scan", True) and time.time() - last_full >= interval:
                await self.scan(full=True)
                last_full = time.time()
            elif s.get("watcher", True) and time.time() - (self.state.get("last") or 0) >= 90:
                await self.scan(full=False)
