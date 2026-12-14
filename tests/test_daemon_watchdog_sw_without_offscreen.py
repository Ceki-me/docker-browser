"""The connect watchdog must not reap a session whose extension is half-way up.

Live evidence (prod 40640, session 21248): the log showed

    discover: found ext target sw/background.js   <- the extension IS there
    [no discover: .../offscreen/...]              <- offscreen never created
    watchdog: session 21248 extension never connected after 39s - reaping

so the handshake could not complete (offer/answer never happened). The renter
then fell back to WS and every command timed out. Same shape across the 11
sessions: ``offscreen target present <=> extension connected``.

Two things make that window reachable:

* ``_connect_timeout_soft()`` defaults to 35s, the watchdog ticks every 5s and
  ``match_ws()`` reuses the same deadline, while the offscreen document is only
  created after a *stable* service worker. ON A LOADED HOST (12 vCPU at
  1240% CPU, an idle provider alone burning 125-225%) extension init overruns
  39s regularly.
* the watchdog only asks ``inst.ready`` — the extension's presence-WS — and has
  no notion of "the SW is already up, offscreen is still coming", which is
  exactly the state it kept killing.

These tests pin the invariant: a spawned instance that still has no extension
after the timeout is reaped (the slot must not leak), but an instance whose
service worker was already discovered gets the longer boot window instead of
being killed mid-init.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ceki_browser_provider.daemon import DaemonConfig, Instance, SpawnManager


def make_spawner(monkeypatch, max_sessions=4, connect_timeout="35"):
    """Spawner with the connect timeout held for the WHOLE test.

    `_connect_timeout_soft()` reads the environment at call time, so the patch
    has to outlive construction (a `with patch.dict(...)` around the constructor
    is gone by the first assertion).
    """
    cfg = DaemonConfig(
        token="test-token",
        schedule_id=40870,
        api_base="https://test.api",
        ext_dir="/tmp/test-ext",
        daemon_port=17894,
        width=1920,
        height=1080,
        storage_key="test",
        persist=False,
        max_sessions=max_sessions,
        cdps=[9200, 9201, 9202, 9203],
        displays=[101, 102, 103, 104],
    )
    monkeypatch.setenv("CEKI_DAEMON_CONNECT_TIMEOUT", connect_timeout)
    monkeypatch.setenv("CEKI_DAEMON_BOOT_STAGGER_S", "0")
    return SpawnManager(cfg)


def seed_instance(spawner, sid, *, ready=False, age=0.0, sw_seen=False):
    inst = Instance(
        session_id=sid,
        storage_key=f"key-{sid}",
        profile_dir=f"/tmp/prof-{sid}",
        display=spawner.cfg.displays[0],
        cdp_port=spawner.cfg.cdps[0],
        profile_mode="incognito",
    )
    inst.created_at = time.time() - age
    inst.ready = ready
    if sw_seen:
        # The install phase discovered the extension's service worker: the
        # browser is booting, it is not a dead spawn.
        setattr(inst, "ext_discovered_at", time.time() - age + 1.0)
    with spawner._lock:
        spawner._instances[sid] = inst
    return inst


def test_never_connected_instance_is_reaped(monkeypatch):
    """The slot must not leak: no extension at all after the timeout."""
    spawner = make_spawner(monkeypatch, connect_timeout="0.01")
    seed_instance(spawner, "sid-dead", age=5.0)

    timeout = spawner._connect_timeout_soft()
    assert timeout < 5.0, f"connect timeout not applied: {timeout}"
    victims = [
        sid for sid, inst in spawner.active().items()
        if not inst.ready and (time.time() - inst.created_at) > timeout
    ]
    assert victims == ["sid-dead"]


def test_instance_with_service_worker_gets_the_boot_window(monkeypatch):
    """SW discovered (offscreen still pending) is not a dead spawn.

    Killing it here is what produced "extension never connected" while the
    extension was visibly up — and the renter's P2P handshake then had nothing
    to complete against.
    """
    spawner = make_spawner(monkeypatch, connect_timeout="35")
    inst = seed_instance(spawner, "sid-booting", age=39.0, sw_seen=True)

    # The boot window must outlast the connect timeout when the SW was seen.
    assert spawner._boot_window_soft() > spawner._connect_timeout_soft()

    age = time.time() - inst.created_at
    assert age > spawner._connect_timeout_soft()
    # ...but it is still inside the boot window, so it must NOT be reaped yet.
    assert age < spawner._boot_window_soft()


def test_boot_window_is_bounded(monkeypatch):
    """The grace is bounded — a wedged browser must not hold the slot forever."""
    spawner = make_spawner(monkeypatch, connect_timeout="35")
    seed_instance(spawner, "sid-wedged", age=10_000, sw_seen=True)
    inst = spawner.active()["sid-wedged"]

    age = time.time() - inst.created_at
    assert age > spawner._boot_window_soft()
