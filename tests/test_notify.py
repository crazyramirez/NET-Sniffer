"""Windows can silence the app from its own settings: the app must notice instead of claiming it notified."""
import asyncio

import pytest

import netsniffer.notify as nt


class Desktop:
    def __init__(self, allowed):
        self.allowed = allowed

    async def has_authorisation(self):
        if isinstance(self.allowed, Exception):
            raise self.allowed
        return self.allowed


def blocked(monkeypatch, allowed, windows=True, desktop=True):
    monkeypatch.setattr(nt, "IS_WINDOWS", windows)
    n = nt.Notifier(None, None, desktop=desktop)
    n._desktop = Desktop(allowed)
    return asyncio.run(n.blocked())


def test_blocked_when_switched_off_in_windows(monkeypatch):
    assert blocked(monkeypatch, False) is True


@pytest.mark.parametrize("case", [
    {"allowed": True},
    {"allowed": OSError("unknown")},              # can't tell: never raise a false alarm
    {"allowed": False, "desktop": False},         # headless: there are no desktop notifications
    {"allowed": False, "windows": False},         # macOS has its own permissions sheet
])
def test_not_blocked(monkeypatch, case):
    assert blocked(monkeypatch, **case) is False
