"""llama-server never outlives Trismegistus by accident: a stubborn one is killed, one left by an earlier
Trismegistus is adopted and stopped, and what keeps running on purpose is said."""
import asyncio
import socket
import subprocess
import sys
import time

import pytest

from trismegistus import oscompat
from trismegistus.config import load_config
from trismegistus.server import LlamaServer

pytestmark = pytest.mark.skipif(not oscompat.IS_LINUX, reason="uses real processes and ports (Linux)")

# a "llama-server" that listens on a port and ignores SIGTERM (like one busy with a long prompt)
FAKE = """
import signal, socket, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen()
print("ready", flush=True)
while True: time.sleep(1)
"""


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _server(tmp_path, monkeypatch):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    cfg = load_config(str(tmp_path / "none.yaml"))
    cfg["server"]["port"] = _free_port()
    cfg["server"]["stop_others"] = []
    return cfg, LlamaServer(cfg)


def _fake(tmp_path, port, ours: LlamaServer | None = None):
    script = tmp_path / "fake_llama_server.py"            # "llama" in the command line, like the real one
    script.write_text(FAKE)
    proc = subprocess.Popen([sys.executable, str(script), str(port)], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    if ours:
        ours.pidfile.write_text(str(proc.pid))
    return proc


def test_shutdown_kills_a_server_that_ignores_sigterm(tmp_path, monkeypatch):
    cfg, srv = _server(tmp_path, monkeypatch)
    proc = _fake(tmp_path, cfg["server"]["port"], ours=srv)
    srv.owned = True
    t = time.monotonic()
    assert asyncio.run(srv.shutdown(wait=0.5)) == []
    assert proc.wait(5) is not None and time.monotonic() - t < 5
    assert not srv.owned


def test_a_server_left_by_an_earlier_trismegistus_is_adopted(tmp_path, monkeypatch):
    """Health answers, same model, and our pid file names it: Trismegistus owns it, so quitting stops it.
    A server some other program started on that port is left alone."""
    cfg, srv = _server(tmp_path, monkeypatch)
    proc = _fake(tmp_path, cfg["server"]["port"], ours=srv)
    srv.health = lambda: asyncio.sleep(0, result="ready")
    srv.served_model = lambda: asyncio.sleep(0, result=cfg["server"]["model_path"])
    srv.served_context = lambda: asyncio.sleep(0, result=64000)
    said = []
    assert asyncio.run(srv.ensure(lambda state, detail="": said.append(detail))) is True
    assert srv.owned and any("earlier Trismegistus" in d for d in said)
    assert asyncio.run(srv.shutdown(wait=0.5)) == []
    assert proc.wait(5) is not None

    cfg2, other = _server(tmp_path / "b", monkeypatch)
    foreign = _fake(tmp_path, cfg2["server"]["port"])           # no pid file: not ours
    try:
        other.health = srv.health
        other.served_model = lambda: asyncio.sleep(0, result=cfg2["server"]["model_path"])
        other.served_context = srv.served_context
        assert asyncio.run(other.ensure()) is True
        assert not other.owned
        assert asyncio.run(other.shutdown(wait=0.5)) == []
        assert foreign.poll() is None                            # still running
    finally:
        foreign.kill()
        foreign.wait(5)


def test_kill_now_at_exit(tmp_path, monkeypatch):
    cfg, srv = _server(tmp_path, monkeypatch)
    proc = _fake(tmp_path, cfg["server"]["port"], ours=srv)
    srv.owned = True
    srv.kill_now(wait=0.3)
    assert proc.wait(5) is not None


def test_quit_says_what_keeps_running(tmp_path, monkeypatch):
    """The server stopped at launch to make room (stop_others) is started again, and the quit notes say so."""
    from trismegistus.tui.app import HermesApp
    cfg, _ = _server(tmp_path, monkeypatch)
    proc = _fake(tmp_path, cfg["server"]["port"])

    async def go():
        app = HermesApp(cfg, cwd=str(tmp_path), start_server=False)
        async with app.run_test(size=(120, 30)):
            app.server.pidfile.write_text(str(proc.pid))
            app.start_server = True     # managed mode: Trismegistus started this server (no real launch here)
            app.server.owned = True
            other = _free_port()
            app.server._save_stopped({str(other): {"argv": ["sleep", "30"], "cwd": str(tmp_path)}})
            await app._stop_server_on_exit()
            return app.exit_notes
    notes = asyncio.run(go())
    assert proc.wait(5) is not None
    assert len(notes) == 1 and notes[0].startswith("Started again") and "restore_on_exit" in notes[0]
    subprocess.run(["pkill", "-f", "^sleep 30$"], check=False)
