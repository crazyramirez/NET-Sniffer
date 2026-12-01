"""Small Cocoa bridges for macOS, via rubicon-objc (bundled on macOS as a dependency of desktop-notifier).

Since macOS 14 the Wi-Fi network name (SSID) is hidden from apps without Location permission:
system_profiler prints "<redacted>" and CoreWLAN returns nil. These helpers read that permission,
ask for it, and read the SSID once it's granted. Every function degrades to "unknown"/None on error.
"""
from __future__ import annotations

import logging
import threading

log = logging.getLogger("netsniffer.macos")

_lock = threading.Lock()
_manager = None  # CLLocationManager; must stay alive while the permission prompt is on screen
AUTHORIZED = {3, 4}  # kCLAuthorizationStatusAuthorizedAlways / AuthorizedWhenInUse


def _value(v):
    """rubicon exposes declared properties as values and plain methods as bound methods."""
    from rubicon.objc import ObjCInstance
    if v is None or isinstance(v, (ObjCInstance, bool, int, float, str, bytes)):
        return v
    return v() if callable(v) else v


def _cls(framework: str, name: str):
    from rubicon.objc import ObjCClass
    from rubicon.objc.runtime import load_library
    load_library(framework)
    return ObjCClass(name)


def _location_manager():
    global _manager
    if _manager is None:
        _manager = _cls("CoreLocation", "CLLocationManager").alloc().init()
    return _manager


def location_status() -> str:
    """'granted', 'denied' (not granted yet, refused, or Location Services off) or 'unknown'."""
    try:
        with _lock:
            cls = _cls("CoreLocation", "CLLocationManager")
            if not _value(cls.locationServicesEnabled):
                return "denied"
            try:
                status = _value(_location_manager().authorizationStatus)  # macOS 11+
            except AttributeError:
                status = _value(cls.authorizationStatus)
            return "granted" if int(status) in AUTHORIZED else "denied"
    except Exception as exc:  # noqa: BLE001
        log.debug("location status unavailable: %r", exc)
        return "unknown"


def request_location() -> None:
    """Show macOS's location prompt (first time only). Core Location expects this on the main thread."""
    try:
        from rubicon.objc import SEL
        with _lock:
            _location_manager().performSelectorOnMainThread(
                SEL("requestWhenInUseAuthorization"), withObject=None, waitUntilDone=False)
    except Exception as exc:  # noqa: BLE001
        log.warning("location permission request failed: %r", exc)


def wifi_ssid() -> str | None:
    """Current Wi-Fi network name, or None when unavailable / hidden by macOS."""
    try:
        client = _value(_cls("CoreWLAN", "CWWiFiClient").sharedWiFiClient)
        iface = _value(client.interface)
        ssid = _value(iface.ssid) if iface is not None else None
        return str(ssid) if ssid else None
    except Exception as exc:  # noqa: BLE001
        log.debug("CoreWLAN ssid unavailable: %r", exc)
        return None
