"""Handshake must fast-fail when the extension's SW CDP target is dead.

Live prod evidence (2026-12-17, providers 43664 / 43666 / 6341, cold first rent):

    storage.set attempt 1/4 failed ... TimeoutError()      <- SW renderer SIGTRAP
    storage.set attempt 2..4 failed ... InvalidStatusCode(500)
    token set (round 0) failed: server rejected WebSocket connection: HTTP 500
    ... (repeated every second for the whole 35s connect window) ...
    handshake: presence-WS did not connect within 35s
    handshake: presence-WS not connected after handshake, relaunching run-phase Chrome once
    <relaunch handles the fresh Chrome in ~3s>

A crashed extension renderer (Chromium CHECK / SIGTRAP, same offset in all four
crash dumps) makes its CDP target answer HTTP 500 forever. `_find_target_ws`
correctly refuses to return a non-connectable target (None), but the handshake
kept retrying the stale URL for the full connect timeout — and the relay ends
the session (session_ended / "extension never connected") before the relaunch
ever runs. The fix: after a few rounds with no connectable target, bail out so
the relaunch guard (5b in _spawn_and_handshake) spawns a fresh Chrome right away.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ceki_browser_provider.daemon import DaemonConfig, Instance, SpawnManager


def make_spawner(max_sessions=1):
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
        cdps=[9200, 9201],
        displays=[101, 102],
    )
    return SpawnManager(cfg)


def make_inst(sid="12345"):
    return Instance(
        session_id=sid,
        storage_key=f"key-{sid}",
        profile_dir=f"/tmp/prof-{sid}",
        display=101,
        cdp_port=9200,
        profile_mode="incognito",
    )


class TestRetryTokenDeadChannel:
    """_retry_token_after_offscreen must not burn the whole connect window on a
    dead CDP target — it has to return quickly so the relaunch can run."""

    def test_aborts_after_two_dead_rounds(self):
        spawner = make_spawner()
        inst = make_inst()
        # Target is gone (None) and the held URL 500s — the crashed-SW shape.
        spawner._find_target_ws = MagicMock(return_value=None)
        spawner._cdp_eval = MagicMock(side_effect=RuntimeError("HTTP 500"))
        with patch.dict(os.environ, {"CEKI_DAEMON_CONNECT_TIMEOUT": "35"}), \
             patch("ceki_browser_provider.daemon.time.sleep") as sleep_mock:
            spawner._retry_token_after_offscreen(inst, "ws://dead/sw", {"sanctum_token": "x"})
        # Two rounds, not ~35s worth of calls.
        assert spawner._cdp_eval.call_count == 2
        assert sleep_mock.call_count <= 3

    def test_does_not_abort_while_target_is_connectable(self):
        """A slow-but-healthy SW keeps the retry loop (no false abort)."""
        spawner = make_spawner()
        inst = make_inst()
        spawner._find_target_ws = MagicMock(return_value="ws://fresh/sw")
        calls = {"n": 0}

        def slow_eval(url, expr):
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("slow")
            inst.ws = MagicMock(state=1)
            return "{}"

        spawner._cdp_eval = MagicMock(side_effect=slow_eval)
        with patch.dict(os.environ, {"CEKI_DAEMON_CONNECT_TIMEOUT": "35"}), \
             patch("ceki_browser_provider.daemon.time.sleep"):
            spawner._retry_token_after_offscreen(inst, "ws://old/sw", {"sanctum_token": "x"})
        assert spawner._cdp_eval.call_count == 3

    def test_returns_when_presence_ws_already_open(self):
        spawner = make_spawner()
        inst = make_inst()
        inst.ws = MagicMock(state=1)
        spawner._find_target_ws = MagicMock(return_value=None)
        spawner._cdp_eval = MagicMock(side_effect=AssertionError("must not eval"))
        spawner._retry_token_after_offscreen(inst, "ws://dead/sw", {"sanctum_token": "x"})
        spawner._cdp_eval.assert_not_called()


class TestHandshakeStorageSetFastFail:
    """The 4-attempt storage.set loop must also bail out when no target is
    connectable, instead of calling _retry_token_after_offscreen on a dead URL."""

    def _run_handshake(self, spawner, inst):
        # Bypass target discovery: hand the handshake a "live" SW url directly.
        spawner._find_target_ws = MagicMock(
            side_effect=lambda i, kind, ext: "ws://sw" if kind == "service_worker" else None
        )
        spawner._find_offscreen_target = MagicMock(return_value=None)
        with patch("ceki_browser_provider.daemon.time.sleep"):
            spawner._handshake(inst)

    def test_aborts_after_unresolved_attempts(self):
        spawner = make_spawner()
        inst = make_inst()
        # First discovery succeeds once; afterwards the SW is gone.
        seq = iter(["ws://sw"])

        def find_ws(i, kind, ext):
            if kind == "service_worker":
                return next(seq, None)
            return None

        spawner._find_target_ws = MagicMock(side_effect=find_ws)
        spawner._find_offscreen_target = MagicMock(return_value=None)
        spawner._cdp_eval = MagicMock(side_effect=RuntimeError("HTTP 500"))
        spawner._retry_token_after_offscreen = MagicMock(
            wraps=spawner._retry_token_after_offscreen
        )
        with patch("ceki_browser_provider.daemon.time.sleep"):
            spawner._handshake(inst)
        # 4 attempts were not burned: it aborted on the second unresolved round.
        assert spawner._cdp_eval.call_count == 2
        spawner._retry_token_after_offscreen.assert_not_called()

    def test_does_not_switch_to_same_dead_url(self):
        """When the offscreen fallback IS the dead SW url, no misleading
        'sticky-fail — switching to offscreen target' log / no extra retry."""
        spawner = make_spawner()
        inst = make_inst()
        inst.offscreen_ws_fallback = "ws://sw"
        seq = iter(["ws://sw"])
        spawner._find_target_ws = MagicMock(
            side_effect=lambda i, kind, ext: next(seq, None) if kind == "service_worker" else None
        )
        spawner._find_offscreen_target = MagicMock(return_value=None)
        spawner._cdp_eval = MagicMock(side_effect=RuntimeError("HTTP 500"))
        spawner._retry_token_after_offscreen = MagicMock()
        with patch("ceki_browser_provider.daemon.time.sleep"):
            spawner._handshake(inst)
        assert spawner._cdp_eval.call_count == 2
        spawner._retry_token_after_offscreen.assert_not_called()
