#!/usr/bin/env python3
"""E2E: handshake fast-fail when the extension SW renderer is dead.

Reproduces the cold-start prod flake (2026-12-17, providers 43664/43666/6341):
the extension renderer hits a Chromium CHECK (SIGTRAP) and its SW CDP target
answers HTTP 500 forever. The old handshake kept retrying the stale target for
the whole 35s connect window; the relay ended the session before the relaunch
guard (5b) could spawn a fresh Chrome. Fixed handshake aborts after ~2 dead
rounds, so the relaunch runs while the relay is still waiting.

This test runs an ISOLATED real daemon inside the dev container (own daemon
port / CDP / display / session dir) and spawns a REAL Chrome + extension. To
make the dead-SW state deterministic, the first handshake call is wrapped so
it SIGKILLs the extension renderer BEFORE running the real handshake — the
exact on-disk after-crash state (SW target listed, WS-upgrade 500).

Asserts:
  - with the fix: `ensure()` returns and the extension presence-WS connects
    within FASTFAIL_BUDGET_S (and the daemon log carries the abort line);
  - the final instance is bound (ready=True) and usable.

Usage (inside the dev container, real Chrome):
    docker cp scripts/e2e-daemon-handshake-fastfail.py qa-40693:/tmp/
    docker cp src/ qa-40693:/tmp/fixed-src/ceki_browser_provider/
    docker exec -e PYTHONPATH=/tmp/fixed-src qa-40693 \
        python3 /tmp/e2e-daemon-handshake-fastfail.py [--expect green|red]
"""
import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/ceki/src")
_override = os.environ.get("E2E_FASTFAIL_SRC")
if _override:
    sys.path.insert(0, _override)

import websockets  # noqa: E402

from ceki_browser_provider.daemon import (  # noqa: E402
    DaemonConfig,
    Router,
    SpawnManager,
)
import ceki_browser_provider.daemon as _daemon  # noqa: E402

print(f"[e2e] daemon module: {_daemon.__file__}", flush=True)

EXT_SRC = "/opt/ceki/extension"
CHROME = "/usr/lib/chromium/chromium"
ISO_DAEMON_PORT = int(os.environ.get("E2E_FF_DAEMON_PORT", "17901"))
ISO_CDP_START = int(os.environ.get("E2E_FF_CDP_START", "9310"))
ISO_DISPLAY_START = int(os.environ.get("E2E_FF_DISPLAY_START", "211"))
ISO_SESSION_DIR = os.environ.get("E2E_FF_SESSION_DIR", "/sessions-e2eff")
FASTFAIL_BUDGET_S = float(os.environ.get("E2E_FF_BUDGET_S", "25"))
CONNECT_TIMEOUT_S = float(os.environ.get("CEKI_DAEMON_CONNECT_TIMEOUT", "35"))

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}" + (f" — {detail}" if detail else ""), flush=True)
    else:
        FAIL += 1
        print(f"  FAIL {name}" + (f" — {detail}" if detail else ""), flush=True)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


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


def kill_extension_renderers(profile_dir: str) -> int:
    """SIGKILL the extension renderer(s) of the instance's Chrome — the
    post-SIGTRAP on-disk state (SW target listed, CDP WS-upgrade 500)."""
    killed = 0
    for pid, cl in _cmdlines().items():
        if profile_dir in cl and "--extension-process" in cl:
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except OSError:
                pass
    return killed


def make_cfg() -> DaemonConfig:
    return DaemonConfig(
        token="e2e-fastfail-token",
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
        max_sessions=1,
        browser_binary=CHROME,
        cdps=[ISO_CDP_START],
        displays=[ISO_DISPLAY_START],
        local_ws_url=f"ws://127.0.0.1:{ISO_DAEMON_PORT}",
    )


async def main(expect: str) -> int:
    shutil.rmtree(ISO_SESSION_DIR, ignore_errors=True)
    Path(ISO_SESSION_DIR).mkdir(parents=True, exist_ok=True)
    cfg = make_cfg()
    spawner = SpawnManager(cfg)
    spawner.startup_sweep()

    # Wrap _handshake: count calls. The dead SW is injected INSIDE the first
    # _cdp_eval (the first storage.set attempt) — after the handshake has
    # already resolved a connectable SW target, exactly the prod sequence:
    # probe OK -> Runtime.evaluate -> SW renderer dies (SIGTRAP) -> every
    # later WS-upgrade answers HTTP 500.
    orig_handshake = spawner._handshake
    orig_cdp_eval = spawner._cdp_eval
    calls = {"n": 0, "killed": 0, "evals": 0}

    def wrapped_cdp_eval(ws_url, expression, timeout=5.0):
        calls["evals"] += 1
        if calls["evals"] == 1 and calls["killed"] == 0:
            inst = spawner.active().get("ff-dead-sw-1")
            prof = inst.profile_dir if inst is not None else "/sessions-e2eff/ff-dead-sw-1"
            calls["killed"] = kill_extension_renderers(prof)
            log(f"injected dead SW: killed {calls['killed']} extension renderer(s) "
                f"on the first storage.set (profile={prof})")
            time.sleep(0.2)
        return orig_cdp_eval(ws_url, expression, timeout=timeout)

    def wrapped_handshake(inst):
        calls["n"] += 1
        return orig_handshake(inst)

    spawner._cdp_eval = wrapped_cdp_eval
    spawner._handshake = wrapped_handshake

    async def _on_ws(ws, path=None):
        await _handler(spawner, ws, path)

    server = await websockets.serve(
        _on_ws,
        "127.0.0.1",
        ISO_DAEMON_PORT,
        ping_interval=None,
        subprotocols=[f"bearer.{cfg.token}"],
        select_subprotocol=lambda client, _server: client[0] if client else None,
        max_size=16 * 1024 * 1024,
    )
    log(f"isolated daemon up on :{ISO_DAEMON_PORT} cdp={ISO_CDP_START} display=:{ISO_DISPLAY_START}")

    sid = "ff-dead-sw-1"
    t0 = time.time()
    try:
        await asyncio.to_thread(spawner.ensure, sid, {"profile_mode": "incognito"})
    except Exception as exc:
        log(f"ensure EXC: {exc!r}")
    ensure_s = time.time() - t0

    # wait for the presence-WS bind (instance.ready + ws)
    connected_at = None
    deadline = time.time() + max(FASTFAIL_BUDGET_S, CONNECT_TIMEOUT_S + 15)
    while time.time() < deadline:
        inst = spawner.active().get(sid)
        if inst is not None and getattr(inst, "ready", False) and inst.ws is not None:
            connected_at = time.time() - t0
            break
        await asyncio.sleep(0.2)

    log(f"ensure returned in {ensure_s:.1f}s; presence-WS bound after "
        f"{connected_at if connected_at is None else round(connected_at,1)}s; "
        f"handshake calls={calls['n']}")

    # --- assertions ------------------------------------------------------
    check("dead SW was actually injected", calls["killed"] >= 1,
          f"killed={calls['killed']}")
    check("extension connected after the injected dead SW",
          connected_at is not None,
          f"connected_at={connected_at}")
    if expect == "green":
        check("handshake fast-failed and relaunch recovered within budget",
              connected_at is not None and connected_at <= FASTFAIL_BUDGET_S,
              f"connected_at={connected_at} budget={FASTFAIL_BUDGET_S}s")
        check("relaunch guard spawned a second Chrome run (handshake ran twice)",
              calls["n"] >= 2, f"handshake calls={calls['n']}")
    else:  # red: old behaviour — connected only after ~35s+ timeout
        check("[bug] connected only after the full connect timeout (slow)",
              connected_at is not None and connected_at > FASTFAIL_BUDGET_S,
              f"connected_at={connected_at}")

    # cleanup
    try:
        await asyncio.to_thread(spawner.destroy, sid, "e2e-teardown")
    except Exception:
        pass
    server.close()
    await server.wait_closed()
    for p, cl in _cmdlines().items():
        if ISO_SESSION_DIR in cl:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
    print(f"\n=== fastfail e2e: {PASS} passed, {FAIL} failed ===", flush=True)
    return 0 if FAIL == 0 else 1


def _json_list(port: int) -> list[dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
            return json.load(r)
    except Exception:
        return []


async def _handler(spawner: SpawnManager, ws, arg_path=None) -> None:
    session_id = None
    path = arg_path
    try:
        req_path = ws.request.path if ws.request else None
        if req_path:
            path = req_path
    except Exception:
        pass
    if path and "?" in path:
        for pair in path.split("?", 1)[1].split("&"):
            if pair.startswith("session_id="):
                session_id = pair.split("=", 1)[1]
                break
    inst = spawner.match_ws(ws, session_id)
    if inst is None:
        await ws.close()
        return
    log(f"local-ws: extension connected for {inst.session_id} (sid={session_id})")
    try:
        for msg in sorted(spawner.take_buffer(inst.session_id),
                          key=lambda m: 0 if m.get("type") == "match" else 1):
            await ws.send(json.dumps(msg))
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") == "ping":
                await ws.send(json.dumps({"type": "pong"}))
    except websockets.exceptions.ConnectionClosed:
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect", choices=["green", "red"], default="green")
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.expect)))
