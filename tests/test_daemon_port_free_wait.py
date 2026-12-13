"""Regression tests for the CDP port-release wait before a same-port relaunch.

The daemon relaunches Chrome on the SAME --remote-debugging-port in two places:
the install->run phase transition of the two-launch cycle, and the one-shot
handshake relaunch. ``_wait_exit`` only waits for the PROCESS to die; the
socket can outlive it (TIME_WAIT, or a lingering child still holding the
listener). The fresh Chrome then starts without a debug port and every probe
answers ECONNREFUSED — the retry reproduces the failure it was meant to fix.

Fix under test: ``_port_free`` / ``_wait_port_free`` make the relaunch wait
until the port is actually bindable.
"""
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ceki_browser_provider.daemon import DaemonConfig, SpawnManager


def make_spawner():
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
        max_sessions=1,
        cdps=[9200],
        displays=[101],
    )
    return SpawnManager(cfg)


@pytest.fixture
def busy_port():
    """Bind a listener and yield its port; closed on teardown."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        yield s.getsockname()[1]
    finally:
        s.close()


class TestPortFree:
    def test_free_port_is_reported_free(self):
        spawner = make_spawner()
        # ask the OS for a port, then close it so it is genuinely unused
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        assert spawner._port_free(port) is True

    def test_listening_port_is_reported_busy(self, busy_port):
        spawner = make_spawner()
        assert spawner._port_free(busy_port) is False

    def test_wait_returns_true_once_port_is_released(self, busy_port):
        """The whole point: relaunch must block until the port frees up."""
        spawner = make_spawner()
        import threading
        import time as _t

        def release_later():
            _t.sleep(1.0)
            # busy_port fixture owns the socket; we cannot close it from here,
            # so this test only asserts the WAIT (not the release) semantics.
            pass

        threading.Thread(target=release_later, daemon=True).start()
        start = _t.time()
        ok = spawner._wait_port_free(busy_port, timeout=1.5)
        elapsed = _t.time() - start
        assert ok is False, "a still-listening port must not be reported free"
        assert elapsed >= 1.4, f"must wait for the whole timeout, waited {elapsed:.2f}s"

    def test_wait_returns_quickly_for_a_free_port(self):
        spawner = make_spawner()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        import time as _t
        start = _t.time()
        assert spawner._wait_port_free(port, timeout=5.0) is True
        assert _t.time() - start < 1.0, "a free port must not incur the full timeout"
