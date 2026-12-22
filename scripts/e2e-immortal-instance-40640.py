#!/usr/bin/env python3
"""E2E: reproduce the prod 40640 immortal-instance cascade (2026-12-22).

Prod provider 40640 (schedule 40640) had session 23865 alive for 21h:
the relay had forgotten the session (no session_ended ever arrived) but the
extension kept its presence-WS open and pinged every 30s. ``LocalWsServer``
counted any extension frame — including heartbeat pings — as activity, so the
abandoned-instance reaper never fired. ``_boot_slot`` grew with the resident
instance (slot 17 -> 96s stagger), the watchdog reaped new instances while
ensure() was still sleeping in the stagger, and the sleeper then launched
Xvfb + two Chromes anyway, leaving orphan Chromes that also held a CDP port
already returned to the pool.

This script starts an ISOLATED real daemon inside a dev provider container
(own daemon port / CDP / display / session dir) and reproduces the scenario
with a real Chrome + extension:

  A. leak via extension heartbeats — spawn + bind a real instance, keep a
     presence-WS dialer sending {"type":"ping"} every second and never deliver
     session_ended. After the short abandon timeout the fixed daemon must reap
     the instance (Chrome dead, CDP/display slots back, _boot_slot reset).
     Pre-fix: instance stays alive on pings alone (RED).
  B. reconnect reconciliation — a real ProviderWsClient against a local fake
     relay: welcome must advertise active_session_ids for ALL live instances,
     and two relay pings that omit an instance must destroy it.
  C. boot stagger cap — with a resident live instance, sequential rents must
     never wait more than the 12s cap (pre-fix: 6 -> 12 -> 18 -> 24 -> 30s).
  D. destroy during the stagger sleep — ensure() must re-check ownership after
     the sleep and NOT spawn Chrome for an already-reaped instance.

Usage (inside a dev provider container, real Chrome):
    docker cp scripts/e2e-immortal-instance-40640.py qa-40693:/tmp/
    docker cp src/ qa-40693:/tmp/fixed-src/ceki_browser_provider/
    docker exec -e E2E_IMMORTAL_SRC=/tmp/fixed-src qa-40693 \
        python3 /tmp/e2e-immortal-instance-40640.py --expect green|red

Pure stdlib + the provider package already in the image; --expect red runs on
the unfixed build (default source), --expect green requires the fix.
"""
import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/ceki/src")
_override = os.environ.get("E2E_IMMORTAL_SRC")
if _override:
    sys.path.insert(0, _override)

import websockets  # noqa: E402

from ceki_browser_provider.daemon import (  # noqa: E402
    DaemonConfig,
    Instance,
    LocalWsServer,
    ProviderWsClient,
    Router,
    SpawnManager,
)

import ceki_browser_provider.daemon as _daemon  # noqa: E402
from ceki_browser_provider import daemon as _daemon_mod  # noqa: E402

print(f"[e2e] daemon module: {_daemon.__file__}", flush=True)

EXT_SRC = "/opt/ceki/extension"
CHROME = "/usr/lib/chromium/chromium"
TOKEN = "e2e-immortal-token"

ISO_DAEMON_PORT = int(os.environ.get("E2E_IMM_D_PORT", "17902"))
ISO_CDP_START = int(os.environ.get("E2E_IMM_CDP_START", "9330"))
ISO_DISPLAY_START = int(os.environ.get("E2E_IMM_DISPLAY_START", "231"))
ISO_SESSION_DIR = os.environ.get("E2E_IMM_SESSION_DIR", "/sessions-e2eimm")
MAX_SESSIONS = 3
ABANDON_TIMEOUT_S = float(os.environ.get("E2E_IMM_ABANDON_TIMEOUT", "10"))
LEAK_PING_EVERY_S = float(os.environ.get("E2E_IMM_PING_EVERY_S", "1"))
LEAK_WINDOW_S = float(os.environ.get("E2E_IMM_LEAK_WINDOW_S", "16"))

PASS = 0
FAIL = 0
RED_FAILURES = []


def check(name: str, cond: bool, detail: str = "", red_expected: bool = False) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}" + (f" — {detail}" if detail else ""), flush=True)
    else:
        FAIL += 1
        if red_expected:
            RED_FAILURES.append(name)
        print(f"  FAIL {name}" + (" RED-EXPECTED" if red_expected else "")
              + (f" — {detail}" if detail else ""), flush=True)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# process / CDP helpers
# ---------------------------------------------------------------------------

def _cmdlines() -> dict[int, str]:
    out = {}
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            out[int(p.name)] = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace"
            )
        except OSError:
            continue
    return out


def procs_under(path: str) -> list[int]:
    return [pid for pid, cl in _cmdlines().items() if path in cl]


def kill_procs_under(path: str) -> None:
    for pid in procs_under(path):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                break
        time.sleep(0.2)


def cdp_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
            return "Browser" in json.load(r)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# isolated real daemon (shared helpers)
# ---------------------------------------------------------------------------

def make_cfg(*, max_sessions=MAX_SESSIONS, cdp_start=ISO_CDP_START,
             display_start=ISO_DISPLAY_START, session_dir=ISO_SESSION_DIR,
             abandon=ABANDON_TIMEOUT_S, ws_url=None) -> DaemonConfig:
    kwargs = dict(
        token=TOKEN,
        schedule_id=0,
        api_base="http://127.0.0.1:1",
        ext_dir=EXT_SRC,
        daemon_port=ISO_DAEMON_PORT,
        width=1280,
        height=720,
        storage_key="session_id",
        persist=False,
        session_dir=session_dir,
        persist_session_dir=session_dir + "-persist",
        max_sessions=max_sessions,
        browser_binary=CHROME,
        cdps=list(range(cdp_start, cdp_start + max_sessions)),
        displays=list(range(display_start, display_start + max_sessions)),
        local_ws_url=ws_url or f"ws://127.0.0.1:{ISO_DAEMON_PORT}",
    )
    if "abandon_timeout" in getattr(DaemonConfig, "__dataclass_fields__", {}):
        kwargs["abandon_timeout"] = abandon
    return DaemonConfig(**kwargs)


class IsoDaemon:
    """Real SpawnManager + real LocalWsServer, no relay connection."""

    def __init__(self) -> None:
        self.cfg = make_cfg()
        self.spawner = SpawnManager(self.cfg)
        self.router = Router(self.spawner)
        self.relay = type("StubRelay", (), {"send": staticmethod(lambda *a, **k: None)})()
        self.local = LocalWsServer(self.cfg, self.spawner, self.relay)
        self.server = None
        self._reaper_stop = None

    async def start(self) -> None:
        shutil.rmtree(ISO_SESSION_DIR, ignore_errors=True)
        Path(ISO_SESSION_DIR).mkdir(parents=True, exist_ok=True)
        self.spawner.startup_sweep()
        self.server = await websockets.serve(
            self.local.handler,
            "127.0.0.1",
            ISO_DAEMON_PORT,
            ping_interval=None,
            subprotocols=[f"bearer.{TOKEN}"],
            select_subprotocol=lambda client, _server: client[0] if client else None,
            max_size=16 * 1024 * 1024,
        )
        # Mirror Daemon._spawn_watchdog's second pass (reap_abandoned every 5s),
        # just with a faster tick so the test window stays short.
        self._reaper_stop = asyncio.Event()
        self._reaper_task = asyncio.create_task(self._reaper_loop())
        log(f"iso-daemon: local-ws on ws://127.0.0.1:{ISO_DAEMON_PORT}")

    async def _reaper_loop(self) -> None:
        while not self._reaper_stop.is_set():
            await asyncio.sleep(1)
            try:
                await asyncio.to_thread(self.spawner.reap_abandoned)
            except Exception:
                pass

    async def stop(self) -> None:
        self._reaper_stop.set()
        try:
            await self._reaper_task
        except Exception:
            pass
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        for sid in list(self.spawner.active().keys()):
            try:
                await asyncio.to_thread(self.spawner.destroy, sid, "e2e-teardown")
            except Exception:
                pass
        kill_procs_under(ISO_SESSION_DIR)


async def presence_loop(session_id: str, stop: asyncio.Event, state: dict) -> None:
    """Play the extension's presence-WS: dial, then ping every second.

    On the pre-fix daemon these pings refresh ``last_activity`` and keep the
    forgotten instance alive forever (the 23865 behaviour). On the fixed
    daemon they are ignored by the reaper.
    """
    while not stop.is_set():
        try:
            ws = await websockets.connect(
                f"ws://127.0.0.1:{ISO_DAEMON_PORT}/?session_id={session_id}",
                subprotocols=[f"bearer.{TOKEN}"],
                ping_interval=None,
                open_timeout=5,
            )
        except Exception as exc:
            state["last_err"] = f"{type(exc).__name__}: {str(exc)[:80]}"
            await asyncio.sleep(0.5)
            continue
        try:
            state["connected"] = True
            state["pings"] = 0

            async def pinger():
                while not stop.is_set():
                    await ws.send(json.dumps({"type": "ping"}))
                    state["pings"] += 1
                    await asyncio.sleep(LEAK_PING_EVERY_S)

            async def reader():
                try:
                    async for _ in ws:
                        pass
                except Exception:
                    pass

            tasks = [asyncio.create_task(pinger()), asyncio.create_task(reader())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                t.result()
        except Exception:
            pass
        finally:
            state["connected"] = False
            try:
                await ws.close()
            except Exception:
                pass
        if not stop.is_set():
            await asyncio.sleep(0.5)


async def spawn_and_bind(d: IsoDaemon, session_id: str, keep: list) -> bool:
    stop = asyncio.Event()
    state: dict = {"connected": False}
    dialer = asyncio.create_task(presence_loop(session_id, stop, state))
    inst = await asyncio.to_thread(d.spawner.ensure, session_id, {"profile_mode": "incognito"})
    if inst is None:
        log(f"{session_id}: ensure() returned None")
        stop.set()
        await dialer
        return False
    log(f"{session_id}: spawned cdp={inst.cdp_port} display=:{inst.display}")
    deadline = time.time() + 25
    while time.time() < deadline:
        cur = d.spawner.active().get(session_id)
        if cur is not None and getattr(cur, "ready", False) and cur.ws is not None:
            log(f"{session_id}: presence-WS bound, ready=True")
            keep.append((stop, dialer))
            return True
        await asyncio.sleep(0.2)
    log(f"{session_id}: presence-WS never bound (last_err={state.get('last_err')})")
    stop.set()
    await dialer
    return False


# ---------------------------------------------------------------------------
# phases
# ---------------------------------------------------------------------------

async def phase_a_leak_by_pings(d: IsoDaemon, keep: list, expect: str) -> None:
    log("--- A: leak via extension heartbeat pings (no session_ended) ---")
    # New relay behaviour: its pings carry `active_sessions`, which is what
    # lets the daemon ignore extension heartbeat pings safely. On the pre-fix
    # build the flag does not exist and the pings keep the instance alive.
    if hasattr(d.spawner, "_relay_lists_sessions"):
        d.spawner._relay_lists_sessions = True
    ok = await spawn_and_bind(d, "leak-1", keep)
    check("A0: instance spawned and extension bound", ok)
    if not ok:
        return
    # If the daemon reaps during the window, the presence dialer must stop so
    # it does not re-dial a dead session (the real extension would too).
    inst = d.spawner.active()["leak-1"]
    port, disp = inst.cdp_port, inst.display

    log(f"leak-1 alive on cdp={port} display=:{disp}; extension pings every "
        f"{LEAK_PING_EVERY_S:.1f}s for {LEAK_WINDOW_S:.0f}s (relay silent)")
    t0 = time.time()
    while time.time() - t0 < LEAK_WINDOW_S:
        cur = d.spawner.active().get("leak-1")
        if cur is None and expect == "green":
            break
        await asyncio.sleep(1)

    for stop, dialer in list(keep):
        stop.set()
        try:
            await asyncio.wait_for(dialer, timeout=5)
        except Exception:
            dialer.cancel()
    keep.clear()

    active = d.spawner.active()
    still = "leak-1" in active
    check("A1: reaper destroys instance despite extension heartbeat pings",
          not still, f"active={list(active)}", red_expected=True)
    if expect == "red":
        check("A1 [bug] abandoned instance is still alive", still, f"active={list(active)}")
        check("A1 [bug] leaked Chrome still serves CDP", cdp_alive(port), f"port {port}")

    check("A2: leaked CDP port is back in the pool", port in d.cfg.cdps,
          f"pool={d.cfg.cdps}", red_expected=True)
    check("A3: leaked display is back in the pool", disp in d.cfg.displays,
          f"displays={d.cfg.displays}", red_expected=True)
    check("A4: leaked Chrome is gone", not cdp_alive(port), f"port {port}",
          red_expected=True)
    check("A5: _boot_slot reset after reap (provider idle)",
          d.spawner._boot_slot == 0, f"_boot_slot={d.spawner._boot_slot}",
          red_expected=True)

    if still:
        # clean the leak for the next phases
        await asyncio.to_thread(d.spawner.destroy, "leak-1", "e2e-teardown")
        kill_procs_under(ISO_SESSION_DIR)


async def phase_b_reconnect(d: IsoDaemon) -> None:
    log("--- B: reconnect reconciliation (welcome active_session_ids + ping active_sessions) ---")
    # Seed instances without real Chrome: this phase tests wire/dict logic.
    for sid in ("seed-a", "seed-b"):
        inst = Instance(
            session_id=sid,
            storage_key=sid,
            profile_dir=os.path.join(ISO_SESSION_DIR, sid),
            display=d.cfg.displays.pop(0),
            cdp_port=d.cfg.cdps.pop(0),
            ready=True,
            handshake_done=True,
        )
        inst.ws = object()
        with d.spawner._lock:
            d.spawner._instances[sid] = inst

    welcomes: list[dict] = []
    pings_sent = 0

    async def fake_relay(ws):
        nonlocal pings_sent
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") == "welcome":
                    welcomes.append(msg)
                    await ws.send(json.dumps({"type": "ping", "active_sessions": ["seed-a"]}))
                    await asyncio.sleep(0.2)
                    await ws.send(json.dumps({"type": "ping", "active_sessions": ["seed-a"]}))
                    pings_sent += 2
        except websockets.exceptions.ConnectionClosed:
            pass

    relay_srv = await websockets.serve(
        fake_relay, "127.0.0.1", 0,
        subprotocols=[f"bearer.{TOKEN}"],
    )
    rport = relay_srv.sockets[0].getsockname()[1]
    old_ws = os.environ.get("CEKI_WS_URL")
    os.environ["CEKI_WS_URL"] = f"ws://127.0.0.1:{rport}/ws/provider"
    try:
        cfg = make_cfg(session_dir=ISO_SESSION_DIR + "-b")
        cfg.relay_idle_timeout = 60.0
        router = Router(d.spawner)
        client = ProviderWsClient(cfg, d.spawner, router)
        client._reconnect_delay = 0.05
        task = asyncio.create_task(client.run())
        try:
            deadline = time.time() + 5
            while not welcomes and time.time() < deadline:
                await asyncio.sleep(0.05)
            check("B1: provider-ws connects and sends welcome", bool(welcomes),
                  f"welcomes={len(welcomes)}")
            if welcomes:
                ids = welcomes[0].get("active_session_ids")
                check("B2: welcome advertises all active session ids",
                      isinstance(ids, list) and set(ids) == {"seed-a", "seed-b"},
                      f"active_session_ids={ids} active_session_id={welcomes[0].get('active_session_id')}",
                      red_expected=True)
            # two pings omit seed-b -> destroy it; seed-a listed -> keep
            deadline = time.time() + 5
            while "seed-b" in d.spawner.active() and time.time() < deadline:
                await asyncio.sleep(0.05)
            active = d.spawner.active()
            check("B3: relay ping omitting an instance reaps it after two misses",
                  "seed-b" not in active, f"active={list(active)}", red_expected=True)
            check("B4: listed instance is still alive", "seed-a" in active,
                  f"active={list(active)}")
        finally:
            client.stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        if old_ws is None:
            os.environ.pop("CEKI_WS_URL", None)
        else:
            os.environ["CEKI_WS_URL"] = old_ws
        relay_srv.close()
        await relay_srv.wait_closed()
        for sid in list(d.spawner.active().keys()):
            inst = d.spawner.active()[sid]
            if inst.cdp_port not in d.cfg.cdps and len(d.cfg.cdps) < d.cfg.max_sessions:
                pass
            d.spawner.destroy(sid, "e2e-teardown-b")


async def phase_b2_legacy_relay(d: IsoDaemon, keep: list, expect: str) -> None:
    """Legacy relay (ping without active_sessions): idle rent must stay alive.

    Until the relay MR lands, a ping is the only liveness signal an idle rent
    has (the extension only heartbeats, and those are no longer counted on the
    new path). A daemon rolled out ahead of the relay must therefore keep
    touching ready instances on a plain ping — otherwise every idle rent is
    killed at the abandon timeout (review finding 1).
    """
    log("--- B2: legacy relay ping (no active_sessions) keeps an idle rent alive ---")
    cfg = make_cfg(session_dir=ISO_SESSION_DIR + "-b2")
    spawner = SpawnManager(cfg)
    client = ProviderWsClient(cfg, spawner, Router(spawner))
    inst = Instance(
        session_id="legacy-idle",
        storage_key="legacy-idle",
        profile_dir=os.path.join(cfg.session_dir, "legacy-idle"),
        display=cfg.displays.pop(0),
        cdp_port=cfg.cdps.pop(0),
        ready=True,
        handshake_done=True,
        last_activity=time.monotonic() - (ABANDON_TIMEOUT_S + 5),
    )
    inst.ws = object()
    with spawner._lock:
        spawner._instances["legacy-idle"] = inst
        spawner._relay_lists_sessions = False

    before = inst.last_activity
    await client._on_message({"type": "ping"})
    touched = inst.last_activity > before
    with _patch(spawner, "_kill_group", lambda *a, **k: None):
        reaped = spawner.reap_abandoned()
    check("B2-1: legacy relay ping refreshes last_activity", touched,
          f"before={before:.1f} after={inst.last_activity:.1f}", red_expected=True)
    check("B2-2: idle rent survives the abandon timeout on a legacy relay",
          "legacy-idle" in spawner.active(), f"reaped={reaped}",
          red_expected=True)

    # New relay: two pings that omit the instance -> it must be reaped.
    await client._on_message({"type": "ping", "active_sessions": []})
    check("B2-3: one miss is tolerated (no premature reap)",
          "legacy-idle" in spawner.active(), f"active={list(spawner.active())}")
    await client._on_message({"type": "ping", "active_sessions": []})
    with _patch(spawner, "_kill_group", lambda *a, **k: None):
        reaped_new = spawner.reap_abandoned()
    check("B2-4: after the relay advertises active_sessions, a forgotten idle "
          "instance is reaped after two misses", "legacy-idle" not in spawner.active(),
          f"reaped={reaped_new} active={list(spawner.active())}",
          red_expected=True)
    for sid in list(spawner.active().keys()):
        spawner.destroy(sid, "e2e-teardown-b2")


def phase_c_stagger_cap() -> None:
    log("--- C: boot stagger cap with a resident live instance ---")
    sess_dir = ISO_SESSION_DIR + "-c"
    shutil.rmtree(sess_dir, ignore_errors=True)
    cfg = make_cfg(max_sessions=4, cdp_start=9340, display_start=241,
                   session_dir=sess_dir, ws_url="ws://127.0.0.1:17999")
    spawner = SpawnManager(cfg)
    resident = Instance(
        session_id="resident",
        storage_key="resident",
        profile_dir=os.path.join(sess_dir, "resident"),
        display=cfg.displays.pop(0),
        cdp_port=cfg.cdps.pop(0),
        ready=True,
        handshake_done=True,
    )
    with spawner._lock:
        spawner._instances["resident"] = resident
        spawner._boot_slot = 1  # resident was spawn #1, like the prod 23865

    sleeps: list[float] = []
    real_sleep = _daemon_mod.time.sleep
    spawned: list[str] = []

    def fake_spawn(inst, params):
        spawned.append(inst.session_id)

    def fake_sleep(delay):
        if delay >= 1:
            sleeps.append(delay)
        real_sleep(0.0001)

    old_stagger = os.environ.get("CEKI_DAEMON_BOOT_STAGGER_S")
    os.environ["CEKI_DAEMON_BOOT_STAGGER_S"] = "6"
    try:
        with _patch(spawner, "_spawn_and_handshake", fake_spawn), \
             _patch(_daemon_mod.time, "sleep", fake_sleep):
            for i in range(4):
                sid = f"stagger-{i}"
                got = spawner.ensure(sid, {})
                assert got is not None
                spawner.destroy(sid, "ended")
    finally:
        if old_stagger is None:
            os.environ.pop("CEKI_DAEMON_BOOT_STAGGER_S", None)
        else:
            os.environ["CEKI_DAEMON_BOOT_STAGGER_S"] = old_stagger

    log(f"stagger sleeps recorded: {sleeps}")
    check("C1: stagger sleeps stay bounded (<= 12s cap) with resident instance",
          all(s <= 12 for s in sleeps), f"sleeps={sleeps}", red_expected=True)
    check("C2: stagger still applies for the parallel burst (6s, 12s seen)",
          any(s == 6 for s in sleeps) and any(s == 12 for s in sleeps),
          f"sleeps={sleeps}")


class _patch:
    """Tiny unittest.mock.patch replacement (script is stdlib-only otherwise)."""

    def __init__(self, obj, attr, value):
        self.obj, self.attr, self.value = obj, attr, value
        self.old = None

    def __enter__(self):
        self.old = getattr(self.obj, self.attr)
        setattr(self.obj, self.attr, self.value)
        return self

    def __exit__(self, *exc):
        setattr(self.obj, self.attr, self.old)


def phase_d_destroy_during_stagger() -> None:
    log("--- D: destroyed during the stagger sleep must not spawn ---")
    sess_dir = ISO_SESSION_DIR + "-d"
    shutil.rmtree(sess_dir, ignore_errors=True)
    cfg = make_cfg(max_sessions=2, cdp_start=9350, display_start=246,
                   session_dir=sess_dir, ws_url="ws://127.0.0.1:17998")
    spawner = SpawnManager(cfg)
    resident = Instance(
        session_id="resident",
        storage_key="resident",
        profile_dir=os.path.join(sess_dir, "resident"),
        display=cfg.displays.pop(0),
        cdp_port=cfg.cdps.pop(0),
        ready=True,
        handshake_done=True,
    )
    with spawner._lock:
        spawner._instances["resident"] = resident
        spawner._boot_slot = 1

    spawned: list[str] = []
    result: dict = {}

    def fake_spawn(inst, params):
        spawned.append(inst.session_id)

    old_stagger = os.environ.get("CEKI_DAEMON_BOOT_STAGGER_S")
    os.environ["CEKI_DAEMON_BOOT_STAGGER_S"] = "2"
    try:
        with _patch(spawner, "_spawn_and_handshake", fake_spawn):
            def worker():
                result["inst"] = spawner.ensure("d1", {})

            t = threading.Thread(target=worker)
            t.start()
            # Wait until d1 is registered, then emulate the watchdog reaping it
            # while ensure() is still asleep in the stagger.
            deadline = time.time() + 3
            while "d1" not in spawner.active() and time.time() < deadline:
                time.sleep(0.01)
            reaped = "d1" in spawner.active()
            if reaped:
                spawner.destroy("d1", "crashed")
            t.join(timeout=5)
    finally:
        if old_stagger is None:
            os.environ.pop("CEKI_DAEMON_BOOT_STAGGER_S", None)
        else:
            os.environ["CEKI_DAEMON_BOOT_STAGGER_S"] = old_stagger

    check("D0: test reaped the instance during the stagger sleep", reaped)
    check("D1: ensure() does NOT spawn Chrome after the instance was reaped",
          "d1" not in spawned, f"spawned={spawned}", red_expected=True)
    check("D2: ensure() returns None for the reaped instance",
          result.get("inst") is None, f"result={result.get('inst')!r}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

async def run(expect: str) -> int:
    d = IsoDaemon()
    await d.start()
    keep: list = []
    log(f"isolated daemon up: max_sessions={MAX_SESSIONS} "
        f"cdps={ISO_CDP_START}..{ISO_CDP_START + MAX_SESSIONS - 1} "
        f"displays={ISO_DISPLAY_START}..{ISO_DISPLAY_START + MAX_SESSIONS - 1} "
        f"abandon_timeout={ABANDON_TIMEOUT_S}s")
    try:
        await phase_a_leak_by_pings(d, keep, expect)
        await phase_b_reconnect(d)
        await phase_b2_legacy_relay(d, keep, expect)
        phase_c_stagger_cap()
        phase_d_destroy_during_stagger()
    finally:
        for stop, dialer in keep:
            stop.set()
            try:
                await asyncio.wait_for(dialer, timeout=5)
            except Exception:
                dialer.cancel()
        await d.stop()
    return finalize(expect)


def finalize(expect: str) -> int:
    print()
    print(f"=== result: pass={PASS} fail={FAIL} "
          f"red_expected_failures={len(RED_FAILURES)} mode=--expect {expect} ===")
    if RED_FAILURES:
        print("--- asserts that only pass after the fix ---")
        for n in RED_FAILURES:
            print(f"    {n}")
    if expect == "red":
        if RED_FAILURES:
            print(">>> REPRODUCED: immortal-instance cascade is present")
            return 0
        print(">>> NOT REPRODUCED — investigate before fixing")
        return 1
    if FAIL == 0:
        print(">>> FIX VERIFIED: reaped despite pings, reconcile works, stagger capped, no orphan spawn")
        return 0
    print(f">>> FIX INCOMPLETE: {FAIL} failing assert(s)")
    return 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect", choices=("red", "green"), default="green")
    args = ap.parse_args()
    try:
        rc = asyncio.run(run(args.expect))
    except Exception:
        traceback.print_exc()
        rc = 2
    sys.exit(rc)


if __name__ == "__main__":
    main()
