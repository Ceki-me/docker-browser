#!/usr/bin/env python3
"""
E2E: client-SDK daemon singleton + health-first discovery (ev 18373 incident).

Regression for the incident where a daemon orphaned after a host restart kept
the port but lost /tmp/ceki-daemon.pid.  Every CLI then decided "no daemon"
from the missing PID file and silently fell to one-shot mode (new WebRTC p2p
per command → 30-90s latency + "ok but not applied" on the page).

What this checks (no live rent required — the fix is about daemon DISCOVERY
and SINGLETON, not about renting):
  A) health-first is_running(): a live daemon on the canonical port is
     reported "running" even when /tmp/ceki-daemon.pid is ABSENT.
  B) singleton lock: two DaemonServer instances cannot both own the lock.
  C) _daemon_request routes to a live daemon (Python or JS) without a PID
     file, instead of falling to one-shot.

Run (pure unit-level, no infra):
  python3 scripts/e2e-daemon-singleton-fix.py

Uses an isolated port so it never collides with a real running daemon.
"""
import http.server
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "python-sdk"))

from ceki_sdk import daemon as dmod  # noqa: E402
from ceki_sdk.cli import _daemon_request  # noqa: E402
from ceki_sdk._exceptions import CekiError  # noqa: E402


PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL {name}" + (f" — {detail}" if detail else ""))


class _HealthServer:
    """Tiny HTTP server answering GET /health {'ok':true} + a POST stub."""

    def __init__(self, port: int) -> None:
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                # Unknown endpoint → structured error → proves the request
                # ROUTED to the daemon rather than being refused as "no daemon".
                body = b'{"ok":false,"error":"not found"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._t.start()
        self.port = port

    def stop(self) -> None:
        self._srv.shutdown()


def main() -> None:
    print("=== e2e daemon singleton + health-first discovery ===", flush=True)
    base_port = int(os.environ.get("CEKI_E2E_DAEMON_PORT", "18996"))
    os.environ["CEKI_DAEMON_PORT"] = str(base_port)

    # ── A) singleton lock exclusivity ────────────────────────────────────
    dmod.LOCK_FILE = os.path.join(
        os.path.dirname(__file__), ".e2e-daemon-singleton.lock"
    )
    s1 = dmod.DaemonServer(port=base_port)
    s2 = dmod.DaemonServer(port=base_port)
    fd1 = s1._acquire_singleton()
    check("singleton: first daemon wins lock", fd1 is not None)
    fd2 = s2._acquire_singleton()
    check("singleton: second daemon refused", fd2 is None)
    s1._release_singleton()
    if os.path.exists(dmod.LOCK_FILE):
        os.unlink(dmod.LOCK_FILE)

    # ── B) health-first is_running with NO pid file ──────────────────────
    srv = _HealthServer(base_port + 1)
    try:
        os.environ["CEKI_DAEMON_PORT"] = str(base_port + 1)
        # Ensure the pid file is absent — the crux of the bug.
        dmod.PID_FILE = os.path.join(os.path.dirname(__file__), ".e2e-no.pid")
        if os.path.exists(dmod.PID_FILE):
            os.unlink(dmod.PID_FILE)
        check(
            "health-first: is_running() True with NO pid file (live daemon on port)",
            dmod.is_running() is True,
        )
        check("health-first: _health_ok() True", dmod._health_ok(base_port + 1))
    finally:
        srv.stop()

    # ── C) _daemon_request routes to live daemon without pid file ────────
    srv2 = _HealthServer(base_port + 2)
    try:
        import asyncio

        os.environ["CEKI_DAEMON_PORT"] = str(base_port + 2)
        from ceki_sdk import cli as cli_mod

        cli_mod.PID_FILE = os.path.join(os.path.dirname(__file__), ".e2e-no2.pid")
        if os.path.exists(cli_mod.PID_FILE):
            os.unlink(cli_mod.PID_FILE)

        async def run():
            try:
                await _daemon_request("/definitely-not-an-endpoint", {})
                return "no-error"
            except CekiError as e:
                return str(e)

        res = asyncio.run(run())
        # A structured "not found" error proves it ROUTED to the daemon,
        # not the (False, None) one-shot fallback.
        check(
            "daemon_request routes to live daemon (not one-shot) w/o pid file",
            "not found" in res,
            f"got: {res!r}",
        )
    finally:
        srv2.stop()

    print(f"\n=== result: {'PASS' if FAIL == 0 else 'FAIL'} ({PASS} passed, {FAIL} failed) ===")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()