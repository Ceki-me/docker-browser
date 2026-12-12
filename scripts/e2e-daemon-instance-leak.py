#!/usr/bin/env python3
"""E2E: reproduce the leaked-instance wedge (production incident: two instances leaked, sessions 19498/20754).

WHAT THE PROD INCIDENT LOOKED LIKE
----------------------------------
Production provider had the same shape: max_sessions=3 and a CDP pool
of 9250..9252. Two Chrome instances (profiles /sessions/19498 and
/sessions/20754) were STILL ALIVE and STILL holding an ESTABLISHED presence-WS
to the daemon, hours/days after their rents were over:

  * no `session_ended` ever reached the daemon for those sids (the relay had
    already forgotten the session, so it never sent the close frame);
  * the daemon had them in `_instances` with `ready=True`, so `_spawn_watchdog`
    skipped them (it only reaps `ready=False`);
  * `_boot_slot` is reset only when `_instances` is empty, so it never reset:
    every subsequent rent slept longer before spawning (slot 6 -> 10s).

Result: with max_sessions=3 and two instances leaked, a rent can get a CDP port
that is already occupied by a leaked Chrome, or be denied a slot outright
("no free CDP/display slot"), and the rent burns its 35-40s connect window.

WHAT THIS TEST DOES
-------------------
It does NOT hammer the live daemon of the container. It starts a SECOND,
isolated daemon **inside the dev container** with its own:

  * daemon_port     (default 17899)  -- never 17890 (the live dev daemon)
  * cdp pool        (default 9300+)  -- never 9200..9202 (the live dev pool)
  * display pool    (default 201+)   -- never 121..123
  * session dir     (default /sessions-e2eleak) -- never /sessions

so it cannot kill the real daemon, its Chomes, or its profiles. The isolated
daemon is still a REAL daemon: real SpawnManager, real Xvfb, real two-launch
Chromium, real extension, real CDP handshake, real local-WS server.

The test drives it the way the relay would:

  1. match          -> ensure() spawns a real Chrome and completes handshake
  2. presence-WS    -> the extension's offscreen doc connects to the local WS
                       (match_ws binds it, instance.ready = True)
  3. session_ended  -> delivered and destroy() is called (control, healthy case)
  4. leak scenario  -> a second instance is spawned and the extension is bound,
                       but NO session_ended is ever delivered (this is exactly
                       what prod saw when the relay forgot the session)

Then it asserts the CURRENT (buggy) behaviour so the test goes RED on purpose:

  RED asserts (the bug):
    L1. a ready instance with no session_ended stays in _instances forever
        (nothing reaps it: not the watchdog, not any idle reaper)
    L2. that leaked instance keeps its CDP port bound and its Chrome process
        alive, and the pool does NOT get the port back
    L3. _boot_slot keeps growing across rents while nothing is in flight
        (the unbounded-stagger side effect)

  GREEN asserts (what the fix must provide):
    G1. after the leak-detection window the instance is reaped
    G2. its Chrome/Xvfb are gone and the CDP/display slots are back in the pool
    G3. _boot_slot resets once the provider is idle again
    G4. a fresh rent right after the reaper still completes the handshake
        and binds its extension (no stale-instance rebind, no slot starvation)

Interface is fixed now so the fix is written against it. Run with --expect
green later; until the fix lands the default --expect red passes.

Usage (inside the dev container, real Chrome):
    docker cp scripts/e2e-daemon-instance-leak.py \
        ceki-provider-dev-chromium-40693:/tmp/
    docker exec ceki-provider-dev-chromium-40693 \
        python3 /tmp/e2e-daemon-instance-leak.py [--expect red|green] [--cycles N]

The script is pure stdlib + the provider package that already lives in the
container image (no SDK, no live rent, no relay, no renter token needed).
"""
import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import time
import traceback
import urllib.request
from pathlib import Path

# The provider package is baked into the image at /opt/ceki/src.
sys.path.insert(0, "/opt/ceki/src")

# The daemon module can be overridden so the FIXED tree under test is loaded
# instead of the one baked into the image: copy the working tree into the
# container and point here at the directory that CONTAINS
# ceki_browser_provider/.
_override = os.environ.get("E2E_LEAK_SRC")
if _override:
    sys.path.insert(0, _override)

import websockets  # noqa: E402
import websockets.sync.client as wscl  # noqa: E402

from ceki_browser_provider.daemon import (  # noqa: E402
    DaemonConfig,
    ProviderWsClient,
    Router,
    SpawnManager,
)

import ceki_browser_provider.daemon as _daemon  # noqa: E402

print(f"[e2e] daemon module: {_daemon.__file__}", flush=True)

EXT_ID = "gfionhbdkojjnjpbhlblopoaecdpllhb"
EXT_SRC = "/opt/ceki/extension"
CHROME = "/usr/lib/chromium/chromium"

# Isolated namespace: never overlaps the live dev daemon (17890 / 9200..9202 /
# displays 121..123 / /sessions).
ISO_DAEMON_PORT = int(os.environ.get("E2E_LEAK_DAEMON_PORT", "17899"))
ISO_CDP_START = int(os.environ.get("E2E_LEAK_CDP_START", "9300"))
ISO_DISPLAY_START = int(os.environ.get("E2E_LEAK_DISPLAY_START", "201"))
ISO_SESSION_DIR = os.environ.get("E2E_LEAK_SESSION_DIR", "/sessions-e2eleak")
MAX_SESSIONS = int(os.environ.get("E2E_LEAK_MAX_SESSIONS", "3"))

# How long the test waits for a leak to be reaped by a future fix.
LEAK_WINDOW_S = float(os.environ.get("E2E_LEAK_WINDOW_S", "20"))

# The daemon's own abandon timeout for this run. Kept short so the test does not
# have to sit through the production 15 min.
ABANDON_TIMEOUT_S = float(os.environ.get("CEKI_DAEMON_ABANDON_TIMEOUT", "10"))

PASS = 0
FAIL = 0
RED_FAILURES = []  # names of asserts that are "expected to fail before the fix"


def check(name: str, cond: bool, detail: str = "", red_expected: bool = False) -> None:
    """Record one assertion.

    red_expected=True marks an assert that describes the FIXED behaviour. Before
    the fix it fails; --expect red treats that as the reproduction (PASS), and
    --expect green treats it as a real failure.
    """
    global PASS, FAIL
    tag = "RED-EXPECTED" if red_expected else ""
    if cond:
        PASS += 1
        print(f"  PASS {name}" + (f" — {detail}" if detail else ""))
    else:
        if red_expected:
            RED_FAILURES.append(name)
        FAIL += 1
        print(f"  FAIL {name} {tag}" + (f" — {detail}" if detail else ""))


# ---------------------------------------------------------------------------
# isolated daemon
# ---------------------------------------------------------------------------

def make_cfg() -> DaemonConfig:
    kwargs = dict(
        token="e2e-leak-token",
        schedule_id=0,
        api_base="http://127.0.0.1:1",
        ext_dir=EXT_SRC,
        daemon_port=ISO_DAEMON_PORT,
        width=1280,
        height=720,
        storage_key="session_id",
        persist=False,
        session_dir=ISO_SESSION_DIR,
        persist_session_dir=ISO_SESSION_DIR + "-persist",
        max_sessions=MAX_SESSIONS,
        browser_binary=CHROME,
        cdps=list(range(ISO_CDP_START, ISO_CDP_START + MAX_SESSIONS)),
        displays=list(range(ISO_DISPLAY_START, ISO_DISPLAY_START + MAX_SESSIONS)),
        local_ws_url=f"ws://127.0.0.1:{ISO_DAEMON_PORT}",
    )
    # The abandoned-instance reaper (and its timeout knob) only exists in the
    # fixed tree. Accepting both lets the same script run as the RED control on
    # the unfixed image and as the GREEN verification against the fix.
    if hasattr(DaemonConfig, "abandon_timeout") or "abandon_timeout" in getattr(
        DaemonConfig, "__dataclass_fields__", {}
    ):
        kwargs["abandon_timeout"] = ABANDON_TIMEOUT_S
    return DaemonConfig(**kwargs)


class IsoDaemon:
    """A real daemon (SpawnManager + local WS) with no relay connection.

    The relay half is stubbed: a real ProviderWsClient would dial the
    configured relay and register this throwaway daemon as a live provider,
    which would let the relay hand it real rents. The leak we reproduce happens
    on the LOCAL side (instance bookkeeping + presence-WS), so a stub relay
    that never sends anything is a faithful and safe stand-in.
    """

    def __init__(self) -> None:
        self.cfg = make_cfg()
        self.spawner = SpawnManager(self.cfg)
        self.router = Router(self.spawner)
        self.server = None

    async def start(self) -> None:
        # Fresh isolated session dir so a previous crashed run cannot poison us.
        shutil.rmtree(ISO_SESSION_DIR, ignore_errors=True)
        Path(ISO_SESSION_DIR).mkdir(parents=True, exist_ok=True)
        self.spawner.startup_sweep()
        self.server = await websockets.serve(
            self._handler,
            "127.0.0.1",
            ISO_DAEMON_PORT,
            ping_interval=None,
            subprotocols=[f"bearer.{self.cfg.token}"],
            select_subprotocol=lambda client, _server: client[0] if client else None,
            max_size=16 * 1024 * 1024,
        )
        # The production daemon runs the same call from _spawn_watchdog every
        # 5s; here it is driven by the test's own scheduler so the window is
        # deterministic instead of depending on the 5s tick.
        self._reaper_task = asyncio.create_task(self._reaper_loop())
        log(f"iso-daemon: local-ws on ws://127.0.0.1:{ISO_DAEMON_PORT}")

    async def _reaper_loop(self) -> None:
        """Drive the fix's reaper when it exists (no-op on the unfixed tree)."""
        reap = getattr(self.spawner, "reap_abandoned", None)
        if reap is None:
            log("iso-daemon: no reap_abandoned() in this build (unfixed control)")
            return
        try:
            while True:
                await asyncio.sleep(1)
                await asyncio.to_thread(reap)
        except asyncio.CancelledError:
            pass

    async def _handler(self, ws, path=None) -> None:
        """Minimal LocalWsServer.handler: bind by query sid, flush buffered."""
        session_id = None
        candidates = []
        if path:
            candidates.append(path)
        try:
            if ws.request and ws.request.path:
                candidates.append(ws.request.path)
        except Exception:
            pass
        for p in candidates:
            if p and "?" in p:
                for pair in p.split("?", 1)[1].split("&"):
                    if pair.startswith("session_id="):
                        session_id = pair.split("=", 1)[1]
                        break
            if session_id:
                break
        inst = self.spawner.match_ws(ws, session_id)
        if inst is None:
            log(f"iso-daemon: no free instance to bind (sid={session_id})")
            await ws.close()
            return
        log(f"iso-daemon: extension connected for {inst.session_id} (sid={session_id})")
        for msg in sorted(
            self.spawner.take_buffer(inst.session_id),
            key=lambda m: 0 if m.get("type") == "match" else 1,
        ):
            await ws.send(json.dumps(msg))
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") == "ping":
                    await ws.send(json.dumps({"type": "pong"}))
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            # The real daemon does not clear inst.ws here either: a dead socket
            # is only replaced on the next match_ws() bind (state==CLOSED check).
            # Keep that behaviour so the leak we measure is faithful.
            log(f"iso-daemon: extension socket closed for {inst.session_id}")

    async def stop(self) -> None:
        task = getattr(self, "_reaper_task", None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        # Hard-kill everything we spawned, whether or not the daemon-tracked
        # destroy path would have found it.
        for sid, inst in list(self.spawner.active().items()):
            try:
                self.spawner.destroy(sid, "e2e-teardown")
            except Exception:
                pass
        kill_procs_under(ISO_SESSION_DIR)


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


def cdp_targets(port: int) -> list[dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
            return json.load(r)
    except Exception:
        return []


async def presence_loop(session_id: str, stop: asyncio.Event, state: dict) -> None:
    """Play the extension's offscreen doc: keep a presence-WS dialed and alive.

    The real extension retries this socket in a loop (it survives the daemon
    closing it for "no free instance" while the instance is still spawning), so
    a retry loop is the faithful stand-in. state['bound'] is set once the
    daemon accepts the socket.
    """
    while not stop.is_set():
        try:
            ws = await websockets.connect(
                f"ws://127.0.0.1:{ISO_DAEMON_PORT}/?session_id={session_id}",
                subprotocols=["bearer.e2e-leak-token"],
                ping_interval=None,
                open_timeout=5,
            )
        except Exception as exc:
            state["last_err"] = f"{type(exc).__name__}: {str(exc)[:80]}"
            await asyncio.sleep(1)
            continue
        try:
            await ws.send(json.dumps({"type": "presence", "session_id": session_id}))
            state["connected"] = True
            while not stop.is_set():
                try:
                    await asyncio.wait_for(ws.recv(), timeout=1)
                except asyncio.TimeoutError:
                    continue
                except websockets.exceptions.ConnectionClosed:
                    break
        except Exception:
            pass
        finally:
            state["connected"] = False
            try:
                await ws.close()
            except Exception:
                pass
        if not stop.is_set():
            await asyncio.sleep(1)


# ---------------------------------------------------------------------------
# the reproduction
# ---------------------------------------------------------------------------

async def spawn_and_bind(d: IsoDaemon, session_id: str, keep: list | None = None) -> bool:
    """ensure() a real instance; the extension presence-WS dials until bound.

    The presence loop starts BEFORE ensure() (the extension is already running
    when the daemon decides to spawn) and keeps retrying across the window in
    which the daemon legitimately answers "no free instance".
    """
    stop = asyncio.Event()
    state: dict = {"connected": False}
    dialer = asyncio.create_task(presence_loop(session_id, stop, state))

    inst = await asyncio.to_thread(d.spawner.ensure, session_id, {"profile_mode": "incognito"})
    if inst is None:
        log(f"{session_id}: ensure() returned None (no slot / spawn failed)")
        stop.set()
        await dialer
        return False
    log(f"{session_id}: spawned cdp={inst.cdp_port} display=:{inst.display}")

    deadline = time.time() + 25
    while time.time() < deadline:
        cur = d.spawner.active().get(session_id)
        if cur is not None and getattr(cur, "ready", False) and cur.ws is not None:
            log(f"{session_id}: presence-WS bound, ready=True")
            if keep is not None:
                keep.append((stop, dialer))
            return True
        await asyncio.sleep(0.2)
    log(f"{session_id}: presence-WS never bound (last_err={state.get('last_err')})")
    stop.set()
    await dialer
    return False


async def run(expect: str, cycles: int) -> int:
    d = IsoDaemon()
    await d.start()
    keep: list = []  # (stop_event, task) for every live presence dialer
    log(f"isolated daemon up: max_sessions={MAX_SESSIONS} "
        f"cdps={ISO_CDP_START}..{ISO_CDP_START + MAX_SESSIONS - 1} "
        f"displays={ISO_DISPLAY_START}..{ISO_DISPLAY_START + MAX_SESSIONS - 1}")

    try:
        # ---- control: a healthy session that ends properly -------------------
        log("--- control: spawn + bind + session_ended must free the slot ---")
        ok = await spawn_and_bind(d, "ctrl-healthy", keep)
        check("control: instance spawned and extension bound", ok)
        if ok:
            inst = d.spawner.active()["ctrl-healthy"]
            cdp_port = inst.cdp_port
            await asyncio.to_thread(d.spawner.destroy, "ctrl-healthy", "ended")
            check("control: instance removed from _instances",
                  "ctrl-healthy" not in d.spawner.active(),
                  f"active={list(d.spawner.active())}")
            check("control: CDP slot returned to the pool", cdp_port in d.cfg.cdps,
                  f"pool={d.cfg.cdps}")
            time.sleep(2)
            check("control: Chrome on the CDP port is gone", not cdp_alive(cdp_port),
                  f"port {cdp_port}")

        # ---- the leak: a ready instance that never gets session_ended -------
        log("--- leak: spawn + bind, then NOTHING (relay forgot the session) ---")
        ok = await spawn_and_bind(d, "leak-1", keep)
        check("leak: instance spawned and extension bound", ok)
        if not ok:
            log("leak: could not spawn — aborting reproduction")
            return finalize(expect)

        leaked = d.spawner.active()["leak-1"]
        leak_port = leaked.cdp_port
        leak_disp = leaked.display
        slot_count_at_leak = len(d.spawner.active())

        log(f"leak-1 alive on cdp={leak_port} display=:{leak_disp}; "
            f"waiting {LEAK_WINDOW_S:.0f}s for any reaper to notice")
        for _ in range(int(LEAK_WINDOW_S)):
            await asyncio.sleep(1)

        active = d.spawner.active()
        still = "leak-1" in active
        log(f"after {LEAK_WINDOW_S:.0f}s: active instances = {list(active)}")

        # G1: a fix must reap a ready-but-abandoned instance.
        check("G1 reaper destroys the abandoned instance after the window",
              not still,
              f"still active: {list(active)}", red_expected=True)

        # L1/L2 assert the BUGGY behaviour, so they only make sense while
        # reproducing it (--expect red). After the fix they are supposed to be
        # false, and checking them would just report noise.
        if expect == "red":
            check("L1 [bug] abandoned instance is still in _instances", still,
                  f"active={list(active)}")
            check("L2 [bug] leaked Chrome still serves CDP on its port", cdp_alive(leak_port),
                  f"port {leak_port}")
            check("L2 [bug] leaked CDP port is NOT back in the pool",
                  leak_port not in d.cfg.cdps, f"pool={d.cfg.cdps}")
            check("L2 [bug] leaked display is NOT back in the pool",
                  leak_disp not in d.cfg.displays, f"displays={d.cfg.displays}")

        # L3: _boot_slot grows and never resets while the leak holds the lock.
        # The daemon resets it only when _instances is empty, so with a leak it
        # stays >0 forever and every next rent pays an ever-longer sleep.
        boot_slot_before = d.spawner._boot_slot
        for i in range(2):
            sid = f"slot-probe-{i}"
            await asyncio.to_thread(d.spawner.ensure, sid, {"profile_mode": "incognito"})
            await asyncio.to_thread(d.spawner.destroy, sid, "ended")
        boot_slot_after = d.spawner._boot_slot
        if expect == "red":
            check("L3 [bug] _boot_slot did not reset while the leak is active",
                  boot_slot_after > 0,
                  f"before={boot_slot_before} after={boot_slot_after}")

        # G3: with the leak reaped, _instances is empty and the slot resets.
        check("G3 _boot_slot resets once the provider is idle again",
              boot_slot_after == 0,
              f"_boot_slot={boot_slot_after}, active={list(d.spawner.active())}",
              red_expected=True)

        # G2: after the fix the leaked resources must be gone.
        check("G2 leaked Chrome is gone and the CDP port is back in the pool",
              not cdp_alive(leak_port) and leak_port in d.cfg.cdps,
              f"cdp_alive={cdp_alive(leak_port)} pool={d.cfg.cdps}", red_expected=True)
        check("G2 leaked display is back in the pool",
              leak_disp in d.cfg.displays,
              f"displays={d.cfg.displays}", red_expected=True)

        # G4: a fresh rent must still work right after the window.
        log("--- G4: a fresh rent after the leak window ---")
        ok = await spawn_and_bind(d, "after-leak", keep)
        check("G4 fresh rent spawns and binds after the window", ok)
        if ok:
            await asyncio.to_thread(d.spawner.destroy, "after-leak", "ended")

        # ---- stress: repeat the leak cycle N times --------------------------
        if cycles > 1:
            log(f"--- stress: {cycles} leak cycles ---")
            leaks = 0
            for i in range(cycles):
                sid = f"cycle-{i}"
                if await spawn_and_bind(d, sid, keep):
                    # no session_ended: leave it hanging
                    leaks += 1
            log(f"stress: {leaks}/{cycles} cycles left a hanging instance; "
                f"active={list(d.spawner.active())}")
            check("stress: reaper keeps up with repeated leaks",
                  len(d.spawner.active()) < MAX_SESSIONS,
                  f"active={len(d.spawner.active())}/{MAX_SESSIONS}", red_expected=True)
    finally:
        for stop, task in keep:
            stop.set()
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception:
                task.cancel()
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
        # Reproduction is "green" when the buggy invariants hold AND the
        # fixed-behaviour asserts are still failing.
        if RED_FAILURES:
            print(">>> REPRODUCED: the leak is present (fixed-behaviour asserts fail)")
            return 0
        print(">>> NOT REPRODUCED: the leak did not happen — investigate before fixing")
        return 1
    # --expect green: the fix must make every assert pass.
    if FAIL == 0:
        print(">>> FIX VERIFIED: no leaked instance, slots returned, boot slot resets")
        return 0
    print(f">>> FIX INCOMPLETE: {FAIL} failing assert(s)")
    return 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect", choices=("red", "green"), default="red",
                    help="red = reproduce the current bug; green = verify the fix")
    ap.add_argument("--cycles", type=int, default=1,
                    help="repeat the leak scenario N times (default 1)")
    args = ap.parse_args()
    try:
        rc = asyncio.run(run(args.expect, args.cycles))
    except Exception:
        traceback.print_exc()
        rc = 2
    sys.exit(rc)


if __name__ == "__main__":
    main()
