"""Windows self-update: a downloaded version must get installed even if the app is always killed at shutdown."""
import hashlib

import pytest

import netsniffer.updater as up
from netsniffer.db import Database


@pytest.fixture
def make(tmp_path, monkeypatch):
    ran, dbs = [], []
    monkeypatch.setattr(up, "FROZEN", True)
    monkeypatch.setattr(up, "IS_WINDOWS", True)
    monkeypatch.setattr(up, "__version__", "1.0.6")
    monkeypatch.setattr(up.subprocess, "Popen", lambda args, **_k: ran.append(args))
    setup = tmp_path / "setup.exe"
    setup.write_bytes(b"installer")

    def _make(version="1.0.7", sha=hashlib.sha256(b"installer").hexdigest(), **settings):
        db = Database(tmp_path / "t.db")
        dbs.append(db)
        db.set_settings({"update_pending": {"version": version, "file": str(setup), "sha256": sha}, **settings})
        return up.Updater(db, None), ran, setup

    yield _make
    for db in dbs:
        db.conn.close()


def test_pending_update_is_installed_at_launch(make):
    u, ran, setup = make()
    assert u.install_pending(background=True)
    assert ran[0][0] == str(setup) and "/RELAUNCH=2" in ran[0]
    # one attempt only: if that installer fails, the next launch starts the app normally
    assert not u.install_pending(background=True) and len(ran) == 1


def test_relaunches_with_window_when_opened_by_the_user(make):
    u, ran, _ = make()
    assert u.install_pending(background=False) and "/RELAUNCH=1" in ran[0]


@pytest.mark.parametrize("kw", [{"version": "1.0.6"}, {"version": "1.0.5"}, {"sha": "0" * 64}, {"auto_update": False}])
def test_pending_update_ignored(make, kw):
    u, ran, _ = make(**kw)
    assert not u.install_pending(background=True) and not ran


def test_missing_download_is_ignored(make):
    u, ran, setup = make()
    setup.unlink()
    assert not u.install_pending(background=True) and not ran
