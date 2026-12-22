"""Reproduction of the prod 40640 "immortal instance" cascade (2026-12-22).

What happened on ceki-provider-prod (schedule 40640):

  1. Session 23865 was spawned on Dec 21 11:01 and stayed in ``_instances``
     for 21+ hours. The relay had forgotten the session (no ``session_ended``
     ever arrived), but the extension kept its presence-WS open and pinged
     every 30 s. ``LocalWsServer.handler`` touched ``last_activity`` on EVERY
     frame — including those heartbeat pings — so ``reap_abandoned()`` never
     fired: the instance was immortal.
  2. ``_boot_slot`` is reset only when ``_instances`` is empty. With one
     immortal resident instance it grew forever: slot 2 -> 6s, slot 8 -> 42s,
     ... slot 17 -> 96s. Every later rent paid a sleep longer than the
     watchdog's 35s connect timeout.
  3. The watchdog reaped the instance WHILE the ensure() thread was still
     sleeping in the stagger (``kill[...]: chrome_pid=None xvfb_pid=None``),
     then the sleeper woke up and launched Xvfb + two Chromes anyway. The
     relaunch guard noticed the instance was no longer owned and returned
     WITHOUT killing the processes it had just launched — leaving orphan
     Chrome trees that also held a CDP port already returned to the pool.
  4. Nothing reconciles after a provider-WS reconnect: the daemon advertises
     only ONE active session (``active_session_id`` = the first instance), and
     the relay silently ignores rejoin claims for sessions it does not know.
     So the daemon is never told the session is gone.

These tests pin the invariants broken by that cascade. They fail on the
pre-fix code and must pass after the daemon/relay fixes.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import websockets

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ceki_browser_provider.daemon import (
    DaemonConfig,
    Instance,
    LocalWsServer,
    ProviderWsClient,
    SpawnManager,
)


def make_cfg(tmp_path, *, max_sessions=3, abandon_timeout="60"):
    return DaemonConfig(
        token="test-token",
        schedule_id=40640,
        api_base="https://test.api",
        ext_dir="/tmp/test-ext",
        daemon_port=17894,
        width=1920,
        height=1080,
        storage_key="test",
        persist=False,
        session_dir=str(tmp_path / "sessions"),
        max_sessions=max_sessions,
        cdps=list(range(9200, 9200 + max_sessions)),
        displays=list(range(151, 151 + max_sessions)),
        abandon_timeout=float(abandon_timeout),
        policy_installed_ext=True,
    )


def seed_ready(spawner, sid, *, idle_for=0.0):
    """Register an already-connected, fully-handshaked instance."""
    with spawner._lock:
        cdp = spawner.cfg.cdps.pop(0)
        disp = spawner.cfg.displays.pop(0)
        inst = Instance(
            session_id=sid,
            storage_key=sid,
            profile_dir=os.path.join(spawner.cfg.session_dir, sid),
            display=disp,
            cdp_port=cdp,
            ready=True,
            handshake_done=True,
        )
        inst.last_activity -= idle_for
        inst.ws = object()
        spawner._instances[sid] = inst
    return inst


class FakeExtWs:
    """Minimal stand-in for the extension's presence-WS inside LocalWsServer."""

    def __init__(self, messages, gate: asyncio.Event | None = None):
        self._msgs = list(messages)
        self._gate = gate
        self.sent: list[str] = []
        self.state = 1  # OPEN
        self.request = None
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._gate is not None:
            await self._gate.wait()
        if self._msgs:
            return self._msgs.pop(0)
        await asyncio.Event().wait()  # keep the socket open until cancelled


# ---------------------------------------------------------------------------
# 1. Extension heartbeat pings must NOT keep a forgotten instance alive
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extension_heartbeat_ping_does_not_refresh_activity(tmp_path):
    """The 23865 shape: extension pings every 30s, relay is silent for >timeout.

    After the bind itself is old, a ``{"type":"ping"}`` frame from the
    extension must not count as a sign of life for the abandoned-instance
    reaper: only relay traffic does.
    """
    cfg = make_cfg(tmp_path, abandon_timeout="60")
    spawner = SpawnManager(cfg)
    # New relay behaviour: its pings carry `active_sessions`, which is what
    # allows the daemon to ignore extension heartbeat pings safely.
    spawner._relay_lists_sessions = True
    relay = MagicMock()
    relay.send = AsyncMock()
    server = LocalWsServer(cfg, spawner, relay)

    inst = seed_ready(spawner, "23865")
    inst.ws = None  # not bound yet — handler will bind it
    inst.ready = False
    gate = asyncio.Event()
    ws = FakeExtWs([json.dumps({"type": "ping"})], gate=gate)

    handler_task = asyncio.create_task(server.handler(ws, "/ws?session_id=23865"))
    try:
        # Let the handler bind and flush (touches last_activity on bind).
        for _ in range(200):
            if inst.ws is ws and inst.ready:
                break
            await asyncio.sleep(0.01)
        assert inst.ws is ws and inst.ready, "handler did not bind the extension socket"

        # Simulate a 21h-old rent: the bind happened long ago.
        inst.last_activity -= 21 * 3600.0

        # Now the extension's 30s heartbeat ping arrives.
        gate.set()
        for _ in range(200):
            if any("pong" in s for s in ws.sent):
                break
            await asyncio.sleep(0.01)
        assert any("pong" in s for s in ws.sent), "extension ping was not processed"

        with patch.object(spawner, "_kill_group"):
            victims = spawner.reap_abandoned()
        assert victims == ["23865"], (
            "an instance whose relay went silent must be reaped even while the "
            "extension keeps sending heartbeat pings"
        )
    finally:
        handler_task.cancel()
        try:
            await handler_task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# 2. A resident instance must not inflate the boot stagger forever
# ---------------------------------------------------------------------------

def test_resident_instance_does_not_inflate_boot_stagger(tmp_path):
    """Sequential rents while one instance stays resident: delay must stay bounded."""
    cfg = make_cfg(tmp_path, max_sessions=3)
    spawner = SpawnManager(cfg)
    seed_ready(spawner, "resident")  # the immortal 23865

    sleeps: list[float] = []
    real_sleep = time.sleep

    def fake_sleep(d):
        sleeps.append(d)

    spawned = []
    with patch.dict(os.environ, {"CEKI_DAEMON_BOOT_STAGGER_S": "6"}, clear=False), \
         patch("ceki_browser_provider.daemon.time.sleep", side_effect=fake_sleep), \
         patch.object(spawner, "_spawn_and_handshake",
                      side_effect=lambda inst, params: spawned.append(inst.session_id)):
        for i in range(6):
            sid = f"s{i}"
            inst = spawner.ensure(sid, {})
            assert inst is not None
            spawner.destroy(sid, "ended")
            real_sleep(0)

    assert len(spawned) == 6
    assert max(sleeps, default=0) <= 12, (
        f"boot stagger must be bounded (cap 12s) regardless of resident instances; got {sleeps}"
    )


def test_parallel_spawns_are_still_staggered_and_capped(tmp_path):
    """4 concurrent ensure() calls still stagger, but the delay never exceeds the cap."""
    cfg = make_cfg(tmp_path, max_sessions=4)
    spawner = SpawnManager(cfg)

    gate = threading.Event()
    entered = threading.Barrier(4, timeout=5)
    sleeps: list[float] = []
    results = {}

    def fake_spawn(inst, params):
        entered.wait()
        gate.wait(timeout=5)

    def worker(sid):
        results[sid] = spawner.ensure(sid, {})

    with patch.dict(os.environ, {"CEKI_DAEMON_BOOT_STAGGER_S": "6"}, clear=False), \
         patch("ceki_browser_provider.daemon.time.sleep", side_effect=lambda d: sleeps.append(d)), \
         patch.object(spawner, "_spawn_and_handshake", side_effect=fake_spawn):
        threads = [threading.Thread(target=worker, args=(f"p{i}",)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        gate.set()
        for t in threads:
            t.join(timeout=5)

    assert all(results.get(f"p{i}") is not None for i in range(4))
    assert sleeps, "parallel spawns must still be staggered"
    assert max(sleeps) <= 12, f"stagger delay must be capped at 12s, got {sleeps}"


# ---------------------------------------------------------------------------
# 3. Destroyed during the stagger sleep => must NOT spawn afterwards
# ---------------------------------------------------------------------------

def test_destroy_during_stagger_sleep_skips_spawn(tmp_path):
    """Watchdog reaps during the stagger sleep; the sleeper must not launch Chrome."""
    cfg = make_cfg(tmp_path, max_sessions=3)
    spawner = SpawnManager(cfg)

    a_entered = threading.Event()
    a_release = threading.Event()
    spawned: list[str] = []

    def fake_spawn(inst, params):
        spawned.append(inst.session_id)
        if inst.session_id == "a":
            a_entered.set()
            a_release.wait(timeout=5)

    thread_sids: dict[int, str] = {}
    destroy_done = threading.Event()

    def fake_sleep(_delay):
        sid = thread_sids.get(threading.get_ident())
        if sid == "b" and not destroy_done.is_set():
            # The watchdog reaps the instance while ensure() sleeps in the stagger.
            spawner.destroy("b", "crashed")
            destroy_done.set()

    results = {}

    def worker(sid):
        thread_sids[threading.get_ident()] = sid
        results[sid] = spawner.ensure(sid, {})

    with patch.dict(os.environ, {"CEKI_DAEMON_BOOT_STAGGER_S": "6"}, clear=False), \
         patch("ceki_browser_provider.daemon.time.sleep", side_effect=fake_sleep), \
         patch.object(spawner, "_spawn_and_handshake", side_effect=fake_spawn):
        ta = threading.Thread(target=worker, args=("a",))
        ta.start()
        assert a_entered.wait(timeout=5), "first spawn did not start"

        tb = threading.Thread(target=worker, args=("b",))
        tb.start()
        tb.join(timeout=5)
        a_release.set()
        ta.join(timeout=5)

    assert destroy_done.is_set(), "stagger sleep was not reached for the second spawn"
    assert "b" not in spawned, (
        "ensure() must re-check ownership after the stagger sleep and NOT spawn "
        "a Chrome for an instance that was destroyed meanwhile"
    )
    assert results.get("b") is None


# ---------------------------------------------------------------------------
# 4. Destroyed during handshake => the already-launched pair must be killed
# ---------------------------------------------------------------------------

def test_early_return_after_destroy_reaps_spawned_pair(tmp_path):
    """The first still_alive check in 5b returns without killing proc2/xvfb."""
    cfg = make_cfg(tmp_path, max_sessions=3)
    spawner = SpawnManager(cfg)

    inst = Instance(
        session_id="24181",
        storage_key="24181",
        profile_dir=os.path.join(str(tmp_path), "sessions", "24181"),
        display=cfg.displays[0],
        cdp_port=cfg.cdps[0],
        profile_mode="incognito",
    )
    inst.ws = None  # extension never connected -> enters relaunch branch
    with spawner._lock:
        spawner._instances["24181"] = inst

    def _popen(pid):
        p = MagicMock()
        p.pid = pid
        return p

    chromes = iter([_popen(1001), _popen(2002)])
    xvfbs = iter([_popen(1000)])
    spawner._launch_chrome = MagicMock(side_effect=lambda *a, **k: next(chromes))
    spawner._launch_xvfb = MagicMock(side_effect=lambda *a, **k: next(xvfbs))
    spawner._discover_ext_id = MagicMock(return_value="extid")
    spawner._maybe_start_debug_capture = MagicMock()
    spawner._wait_port_free = MagicMock(return_value=True)
    signalled: list[int] = []
    spawner._kill_proc_group = MagicMock(side_effect=lambda pid: signalled.append(pid))
    spawner._kill_group = MagicMock(side_effect=lambda i: signalled.extend(
        p for p in (i.chrome_pid, i.xvfb_pid) if p
    ))
    spawner._wait_exit = MagicMock()

    def fake_handshake(inst):
        # session_ended lands while the run-phase handshake is in flight:
        # destroy() pops the instance (with chrome_pid/xvfb_pid set, or not).
        with spawner._lock:
            spawner._instances.pop(inst.session_id, None)

    spawner._handshake = MagicMock(side_effect=fake_handshake)

    with patch("ceki_browser_provider.daemon._pid_alive", return_value=True), \
         patch("ceki_browser_provider.daemon.time.sleep"):
        spawner._spawn_and_handshake(inst, {})

    # The run-phase Chrome (2002) and the Xvfb (1000) were launched by this very
    # call and must be killed on the destroyed-while-handshaking path. Killing
    # only the install-phase chrome (1001) is not enough — that is the leak.
    assert 2002 in signalled, (
        "the early 'destroyed while handshaking — skipping relaunch' path must "
        "kill the run-phase Chrome it already launched instead of orphaning it"
    )
    assert 1000 in signalled, "the Xvfb launched for this instance must be killed too"


# ---------------------------------------------------------------------------
# 5. Reconnect reconciliation: welcome advertises ALL active sessions
# ---------------------------------------------------------------------------

class FakeRelay:
    def __init__(self, pings_per_conn: list[dict] | None = None):
        self.connections = 0
        self.welcomes: list[dict] = []
        self._server = None
        self.port = None
        # Optional scripted pings sent right after each welcome, one entry per
        # connection (e.g. new-format ping on conn 1, legacy on conn 2).
        self.pings_per_conn = pings_per_conn or []

    async def handler(self, ws):
        self.connections += 1
        conn = self.connections
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") == "welcome":
                    self.welcomes.append(msg)
                    if conn <= len(self.pings_per_conn):
                        ping = self.pings_per_conn[conn - 1]
                        if ping is not None:
                            await ws.send(json.dumps(ping))
        except websockets.exceptions.ConnectionClosed:
            pass

    async def start(self):
        self._server = await websockets.serve(
            self.handler, "127.0.0.1", 0,
            subprotocols=["bearer.test-token"],
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self):
        if self._server:
            self._server.close()
            await self._server.wait_closed()


@pytest.mark.asyncio
async def test_welcome_advertises_all_active_sessions(tmp_path):
    """On reconnect the daemon must tell the relay about every live instance.

    The old welcome carried a single ``active_session_id`` (first instance
    only), so a relay that forgot session #2 could never tell the daemon
    about it.
    """
    relay = FakeRelay()
    await relay.start()
    cfg = make_cfg(tmp_path, max_sessions=3)
    cfg.relay_idle_timeout = 60.0
    try:
        with patch.dict(os.environ, {"CEKI_WS_URL": f"ws://127.0.0.1:{relay.port}/ws/provider"},
                        clear=False):
            spawner = SpawnManager(cfg)
            seed_ready(spawner, "s-23865")
            seed_ready(spawner, "s-24181")
            router = MagicMock()
            router.active_session_id.return_value = "s-23865"
            client = ProviderWsClient(cfg, spawner, router)
            client._reconnect_delay = 0.05
            task = asyncio.create_task(client.run())
            try:
                for _ in range(200):
                    if relay.welcomes:
                        break
                    await asyncio.sleep(0.01)
                assert relay.welcomes, "no welcome received"
                w = relay.welcomes[0]
                assert w.get("active_session_id") == "s-23865"  # legacy field kept
                assert set(w.get("active_session_ids") or []) == {"s-23865", "s-24181"}, (
                    "welcome must advertise all active sessions for reconnect reconciliation"
                )
            finally:
                client.stop()
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
    finally:
        await relay.stop()


# ---------------------------------------------------------------------------
# 6. Relay ping reconciliation: sessions the relay does not list get reaped
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_relay_ping_without_session_reaps_after_two_misses(tmp_path):
    cfg = make_cfg(tmp_path, max_sessions=3)
    spawner = SpawnManager(cfg)
    seed_ready(spawner, "forgotten")
    seed_ready(spawner, "live")
    client = ProviderWsClient(cfg, spawner, MagicMock())

    with patch.object(spawner, "_kill_group"):
        # Relay lists only "live": "forgotten" is unknown to it.
        await client._on_message({"type": "ping", "active_sessions": ["live"]})
        assert "forgotten" in spawner.active(), (
            "one missing ping is not enough — avoid killing on a transient state"
        )
        await client._on_message({"type": "ping", "active_sessions": ["live"]})

    assert "forgotten" not in spawner.active(), (
        "an instance the relay no longer lists must be destroyed after repeated pings"
    )
    assert "live" in spawner.active()


@pytest.mark.asyncio
async def test_relay_ping_listing_session_keeps_it_alive(tmp_path):
    cfg = make_cfg(tmp_path, max_sessions=3, abandon_timeout="60")
    spawner = SpawnManager(cfg)
    inst = seed_ready(spawner, "live", idle_for=600)
    client = ProviderWsClient(cfg, spawner, MagicMock())

    before = inst.last_activity
    await client._on_message({"type": "ping", "active_sessions": ["live"]})

    assert "live" in spawner.active()
    assert inst.last_activity > before, (
        "a relay ping that lists the session is proof the rent is alive — touch it"
    )


@pytest.mark.asyncio
async def test_relay_ping_without_list_field_is_legacy_safe(tmp_path):
    """Old relay ping has no active_sessions — must not destroy anything.

    Legacy compat: a relay ping (and an extension heartbeat ping) must keep
    idle rents alive until the relay advertises active_sessions — otherwise
    rolling out this daemon ahead of the relay would reap healthy idle rents.
    """
    cfg = make_cfg(tmp_path, max_sessions=3, abandon_timeout="60")
    spawner = SpawnManager(cfg)
    inst = seed_ready(spawner, "keep", idle_for=600)
    client = ProviderWsClient(cfg, spawner, MagicMock())

    before = inst.last_activity
    for _ in range(3):
        await client._on_message({"type": "ping"})

    assert "keep" in spawner.active()
    assert inst.last_activity > before, (
        "on a legacy relay the ping is the only liveness signal an idle rent has"
    )
    with patch.object(spawner, "_kill_group"):
        assert spawner.reap_abandoned() == []


@pytest.mark.asyncio
async def test_legacy_relay_extension_heartbeat_keeps_idle_rent_alive(tmp_path):
    """Before the relay advertises active_sessions, extension pings still count."""
    cfg = make_cfg(tmp_path, abandon_timeout="60")
    spawner = SpawnManager(cfg)  # _relay_lists_sessions stays False (legacy)
    relay = MagicMock()
    relay.send = AsyncMock()
    server = LocalWsServer(cfg, spawner, relay)

    inst = seed_ready(spawner, "idle-1")
    inst.ws = None
    inst.ready = False
    gate = asyncio.Event()
    ws = FakeExtWs([json.dumps({"type": "ping"})], gate=gate)

    handler_task = asyncio.create_task(server.handler(ws, "/ws?session_id=idle-1"))
    try:
        for _ in range(200):
            if inst.ws is ws and inst.ready:
                break
            await asyncio.sleep(0.01)
        inst.last_activity -= 61.0
        gate.set()
        for _ in range(200):
            if any("pong" in s for s in ws.sent):
                break
            await asyncio.sleep(0.01)
        with patch.object(spawner, "_kill_group"):
            assert spawner.reap_abandoned() == [], (
                "legacy relay: an idle rent kept alive only by extension pings "
                "must not be reaped"
            )
    finally:
        handler_task.cancel()
        try:
            await handler_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_relay_capability_resets_on_reconnect(tmp_path):
    """Relay downgrade within one daemon lifetime must not stay on the new path.

    The flag turns on once a ping carries `active_sessions`. If the relay then
    goes back to an older binary (legacy ping, no active_sessions), a latched
    True would make the daemon ignore both relay and extension pings → idle
    rents reaped at the abandon timeout. run() resets the flag on every
    reconnect so the next connection re-detects the relay.
    """
    relay = FakeRelay(pings_per_conn=[
        {"type": "ping", "ts": 1, "active_sessions": []},  # new relay
        {"type": "ping", "ts": 2},                          # legacy after reconnect
    ])
    await relay.start()
    cfg = make_cfg(tmp_path, max_sessions=3, abandon_timeout="60")
    cfg.relay_idle_timeout = 60.0
    try:
        with patch.dict(os.environ, {"CEKI_WS_URL": f"ws://127.0.0.1:{relay.port}/ws/provider"},
                        clear=False):
            spawner = SpawnManager(cfg)
            inst = seed_ready(spawner, "idle-1", idle_for=600)
            router = MagicMock()
            router.active_session_id.return_value = "idle-1"
            client = ProviderWsClient(cfg, spawner, router)
            client._reconnect_delay = 0.05
            task = asyncio.create_task(client.run())
            try:
                for _ in range(300):
                    if spawner._relay_lists_sessions and relay.connections == 1:
                        break
                    await asyncio.sleep(0.01)
                assert spawner._relay_lists_sessions, "new-format ping must enable the flag"

                # Force a reconnect: the next connection is a legacy relay.
                client.ws.transport.abort()
                for _ in range(400):
                    if relay.connections >= 2:
                        break
                    await asyncio.sleep(0.01)
                assert relay.connections >= 2, "client did not reconnect"
                for _ in range(300):
                    if not spawner._relay_lists_sessions:
                        break
                    await asyncio.sleep(0.01)

                assert spawner._relay_lists_sessions is False, (
                    "flag must reset on reconnect so a legacy relay re-enables the "
                    "legacy-ping touch"
                )
                # legacy ping on the new connection touches the idle instance
                before = inst.last_activity
                await client._on_message({"type": "ping"})
                assert inst.last_activity > before
                with patch.object(spawner, "_kill_group"):
                    assert spawner.reap_abandoned() == []
            finally:
                client.stop()
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
    finally:
        await relay.stop()


@pytest.mark.asyncio
async def test_reconcile_destroy_runs_off_the_event_loop(tmp_path):
    """destroy() in reconcile must not block the event loop (slow _kill_group)."""
    cfg = make_cfg(tmp_path, max_sessions=3)
    spawner = SpawnManager(cfg)
    inst = seed_ready(spawner, "forgotten")
    client = ProviderWsClient(cfg, spawner, MagicMock())
    client.spawner._relay_lists_sessions = True

    def slow_destroy(sid, reason):
        time.sleep(0.3)
        spawner._instances.pop(sid, None)

    client._unlisted_misses["forgotten"] = 1
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.02)

    tick_task = asyncio.create_task(ticker())
    try:
        with patch.object(spawner, "destroy", side_effect=slow_destroy):
            await client._on_message({"type": "ping", "active_sessions": []})
    finally:
        tick_task.cancel()
        try:
            await tick_task
        except asyncio.CancelledError:
            pass

    assert ticks >= 5, (
        f"event loop was blocked during reconcile destroy (ticks={ticks})"
    )
