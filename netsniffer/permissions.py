"""macOS privacy permissions the desktop app depends on: live status, prompting and System Settings deep links.

- Local Network (required): without it macOS 15+ silently drops every packet the app sends to the LAN, so only
  this Mac is ever discovered.
- Notifications (recommended): alerts for new devices, intruders and outages.
"""
from __future__ import annotations

import asyncio
import subprocess
from typing import TYPE_CHECKING

from .config import IS_MAC
from .net import arp

if TYPE_CHECKING:
    from .app import Context

SETTINGS_URLS = {
    "local_network": "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork",
    "notifications": "x-apple.systempreferences:com.apple.Notifications-Settings.extension",
}
NAMES = tuple(SETTINGS_URLS)


def applicable(ctx: Context) -> bool:
    return IS_MAC and not ctx.headless


async def status(ctx: Context) -> dict:
    gw = ctx.engine.net.get("gateway")
    if gw:
        lan = "denied" if await asyncio.to_thread(arp.lan_access_denied, gw) else "granted"
    else:
        lan = "unknown"
    auth = await ctx.notifier.authorised()
    notif = "unknown" if auth is None else "granted" if auth else "denied"
    return {"local_network": lan, "notifications": notif}


async def request(ctx: Context, name: str) -> None:
    """Ask macOS for the permission. Shows the system prompt the first time; a no-op once decided."""
    if name == "local_network":
        # the first LAN packet is what triggers macOS's "find devices on local networks" prompt
        await asyncio.to_thread(arp.lan_access_denied, ctx.engine.net.get("gateway"))
    elif name == "notifications":
        await ctx.notifier.request_authorisation()


def open_settings(name: str) -> None:
    subprocess.Popen(["/usr/bin/open", SETTINGS_URLS[name]], stdin=subprocess.DEVNULL,  # noqa: S603
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
