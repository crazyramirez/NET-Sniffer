"""macOS privacy permissions the desktop app depends on: live status, prompting and System Settings deep links.

- Local Network (required): without it macOS 15+ silently drops every packet the app sends to the LAN, so only
  this Mac is ever discovered.
- Notifications (recommended): alerts for new devices, intruders and outages.
- Location (recommended): macOS 14+ hides the Wi-Fi network name from apps without it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING

from .config import FROZEN, IS_MAC
from .net import arp

if TYPE_CHECKING:
    from .app import Context

log = logging.getLogger("netsniffer.permissions")

BUNDLE_ID = "app.netsniffer.desktop"
SETTINGS_URLS = {
    "local_network": "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork",
    "notifications": f"x-apple.systempreferences:com.apple.Notifications-Settings.extension?id={BUNDLE_ID}",
    "location": "x-apple.systempreferences:com.apple.preference.security?Privacy_LocationServices",
}
NAMES = tuple(SETTINGS_URLS)
WINDOWS_NOTIFICATIONS_URL = "ms-settings:notifications"
# A request answered faster than this never showed the macOS prompt (already decided, or refused outright).
PROMPT_MIN_S = 1.5
_wifi_refresh_ts = -1e9


def applicable(ctx: Context) -> bool:
    return IS_MAC and not ctx.headless


def app_location() -> str:
    """Where the .app runs from. Opened from the DMG or quarantined in Downloads, macOS runs a read-only
    copy (App Translocation) that can't register for notifications or keep permissions."""
    if not (IS_MAC and FROZEN):
        return "ok"
    path = sys.executable
    if "/AppTranslocation/" in path:
        return "translocated"
    if path.startswith("/Volumes/"):
        return "dmg"
    return "ok"


async def status(ctx: Context) -> dict:
    gw = ctx.engine.net.get("gateway")
    if gw:
        lan = "denied" if await asyncio.to_thread(arp.lan_access_denied, gw) else "granted"
    else:
        lan = "unknown"
    auth = await ctx.notifier.authorised()
    notif = "unknown" if auth is None else "granted" if auth else "denied"
    from . import macos
    loc = await asyncio.to_thread(macos.location_status)
    global _wifi_refresh_ts
    if loc == "granted" and (ctx.engine.net.get("wifi") or {}).get("ssid_hidden")             and time.monotonic() - _wifi_refresh_ts > 30:
        _wifi_refresh_ts = time.monotonic()
        asyncio.create_task(ctx.engine.refresh_network(public=False))  # the Wi-Fi name is readable now
    return {"local_network": lan, "notifications": notif, "location": loc, "app_location": app_location()}


async def request(ctx: Context, name: str) -> None:
    """Ask macOS for the permission. Shows the system prompt the first time; once the user has decided,
    macOS won't ask again, so go straight to the app's page in System Settings instead."""
    if name == "local_network":
        # the first LAN packet is what triggers macOS's "find devices on local networks" prompt
        await asyncio.to_thread(arp.lan_access_denied, ctx.engine.net.get("gateway"))
    elif name == "notifications":
        t0 = time.monotonic()
        ok = await ctx.notifier.request_authorisation()
        log.info("notification authorisation: granted=%s (%.1fs)", ok, time.monotonic() - t0)
        if not ok and time.monotonic() - t0 < PROMPT_MIN_S:
            open_settings(name)
    elif name == "location":
        from . import macos
        await asyncio.to_thread(macos.request_location)
        await asyncio.sleep(PROMPT_MIN_S)  # macOS answers asynchronously; give its prompt time to appear


def open_settings(name: str) -> None:
    subprocess.Popen(["/usr/bin/open", SETTINGS_URLS[name]], stdin=subprocess.DEVNULL,  # noqa: S603
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_windows_notifications() -> None:
    os.startfile(WINDOWS_NOTIFICATIONS_URL)  # noqa: S606
