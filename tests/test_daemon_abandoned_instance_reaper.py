"""Regression tests for the abandoned-instance reaper (production leak: two instances stayed alive for days).

Production provider (max_sessions=3, cdp_pool 9250..9252)
kept TWO Chrome instances alive for days after their rents were over:

- sessions 19498 and 20754 were still in ``_instances`` with ``ready=True``;
- both held an ESTABLISHED presence-WS and a live CDP port (9251/9252);
- no ``session_ended`` ever arrived for them (the relay had already forgotten
  the session, so it never sent the close frame);
- ``_spawn_watchdog`` only reaps ``ready=False`` instances, so it skipped them;
- ``_boot_slot`` is reset only when ``_instances`` is empty, so every later
  rent paid an ever-longer boot sleep (slot 6 -> 10s and growing).

Result: the leaked instances permanently held CDP/display slots.

Fix under test:
1. ``Instance.last_activity`` is refreshed on spawn, on every relay frame
   (``_deliver``) and on every extension frame (local-WS loop).
2. ``SpawnManager.reap_abandoned()`` destroys READY instances that have been
   silent for longer than ``CEKI_DAEMON_ABANDON_TIMEOUT``; ``destroy()`` then
   returns the CDP/display slots to the pool (existing behaviour).
3. The periodic watchdog calls it, so the reap also happens in production.
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ceki_browser_provider.daemon import DaemonConfig, Instance, SpawnManager


def make_spawner(max_sessions=3, abandon_timeout="900"):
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
        cdps=list(range(9200, 9200 + max_sessions)),
        displays=list(range(101, 101 + max_sessions)),
        abandon_timeout=float(abandon_timeout),
    )
    with patch.dict(
        os.environ,
        {
            "CEKI_DAEMON_CONNECT_TIMEOUT": "35",
            "CEKI_DAEMON_BOOT_STAGGER_S": "0",
            "CEKI_DAEMON_ABANDON_TIMEOUT": abandon_timeout,
        },
        clear=False,
    ):
        return SpawnManager(cfg)


def add_ready_instance(spawner, sid, *, idle_for=0.0):
    """Register an already-connected, fully-handshaked instance (no real Chrome)."""
    with spawner._lock:
        cdp = spawner.cfg.cdps.pop(0)
        disp = spawner.cfg.displays.pop(0)
        inst = Instance(
            session_id=sid,
            storage_key=sid,
            profile_dir=f"/tmp/profiles/{sid}",
            display=disp,
            cdp_port=cdp,
            ready=True,
            handshake_done=True,
        )
        inst.last_activity -= idle_for
        inst.ws = object()  # any non-None handle: "extension is connected"
        spawner._instances[sid] = inst
    return inst


class TestReapAbandoned:
    def test_ready_instance_with_no_activity_is_reaped(self):
        """The prod leak: connected instance, relay gone, no session_ended."""
        spawner = make_spawner(abandon_timeout="60")
        inst = add_ready_instance(spawner, "leaked", idle_for=61)

        with patch.object(spawner, "_kill_group"):
            victims = spawner.reap_abandoned()

        assert victims == ["leaked"]
        assert "leaked" not in spawner.active()
        # and the slots are back, so the next rent can use them
        assert inst.cdp_port in spawner.cfg.cdps
        assert inst.display in spawner.cfg.displays

    def test_active_instance_is_not_reaped(self):
        """A rent that keeps talking to the daemon must survive the sweep."""
        spawner = make_spawner(abandon_timeout="60")
        add_ready_instance(spawner, "live", idle_for=59)

        with patch.object(spawner, "_kill_group"):
            assert spawner.reap_abandoned() == []
        assert "live" in spawner.active()

    def test_touch_keeps_an_instance_alive(self):
        """A single relay/extension frame resets the abandon clock."""
        spawner = make_spawner(abandon_timeout="60")
        add_ready_instance(spawner, "live", idle_for=600)

        spawner.touch("live")

        with patch.object(spawner, "_kill_group"):
            assert spawner.reap_abandoned() == []
        assert "live" in spawner.active()

    def test_spawning_instances_are_left_to_the_connect_watchdog(self):
        """ready=False is the OTHER watchdog's job — do not double-reap."""
        spawner = make_spawner(abandon_timeout="60")
        inst = add_ready_instance(spawner, "spawning", idle_for=600)
        inst.ready = False

        with patch.object(spawner, "_kill_group"):
            assert spawner.reap_abandoned() == []
        assert "spawning" in spawner.active()

    def test_instance_still_handshaking_is_not_reaped(self):
        """match_ws flips ready=True mid-handshake; the reaper must not bite.

        The extension's presence socket can bind while the two-launch Chrome is
        still spawning, so ``ready`` alone would let the reaper destroy a live
        spawn (observed on the dev e2e: the instance was killed between CDP
        storage.set attempts 3 and 4). ``handshake_done`` gates that out.
        """
        spawner = make_spawner(abandon_timeout="60")
        inst = add_ready_instance(spawner, "handshaking", idle_for=600)
        inst.handshake_done = False

        with patch.object(spawner, "_kill_group"):
            assert spawner.reap_abandoned() == []
        assert "handshaking" in spawner.active()

    def test_touch_unknown_session_is_a_noop(self):
        spawner = make_spawner()
        spawner.touch("nope")  # must not raise
        assert spawner.active() == {}

    def test_timeout_is_configurable(self):
        spawner = make_spawner(abandon_timeout="120")
        assert spawner._abandon_timeout() == 120.0

    def test_repeated_leaks_do_not_exhaust_the_pool(self):
        """The prod failure mode: each leak permanently eats one slot."""
        spawner = make_spawner(max_sessions=3, abandon_timeout="60")
        with patch.object(spawner, "_kill_group"):
            for i in range(6):
                add_ready_instance(spawner, f"leak-{i}", idle_for=61)
                spawner.reap_abandoned()
        assert spawner.active() == {}
        assert sorted(spawner.cfg.cdps) == [9200, 9201, 9202]
        assert sorted(spawner.cfg.displays) == [101, 102, 103]
