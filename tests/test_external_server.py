"""External server (autostart off / --no-server, e.g. InferSSD): Trismegistus chats with it, adopts its real
model and context, reports its errors as its own (never Trismegistus's stale llama-server.log), never stops
or restarts it, and connects when it comes up late. A managed server still shows its own log."""
import asyncio
import socket
import subprocess
import sys

import pytest

from trismegistus import oscompat
from trismegistus.config import load_config
from trismegistus.tui.app import HermesApp

pytestmark = pytest.mark.skipif(not oscompat.IS_LINUX, reason="real processes and ports (Linux)")

# a llama.cpp-style OpenAI server, run as its own process ("llama" in its command line, like InferSSD's engine)
FAKE = r'''
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port, mode, n_ctx = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
MODEL = "/models/Qwen3.8-Flash-Next/Qwen3.8-Flash-Next-IQ4_XS-00001-of-00003.gguf"
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/health": return self._json(200, {"status": "ok"})
        if self.path == "/props":
            return self._json(200, {"default_generation_settings": {"n_ctx": n_ctx}, "model_path": MODEL})
        self._json(404, {"error": {"message": "not found"}})
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path != "/v1/chat/completions": return self._json(404, {"error": {"message": "not found"}})
        if mode == "slow":                      # says nothing while it "reads the prompt"
            import time; time.sleep(2.5)
        if mode == "error":
            return self._json(500, {"error": {"code": 500, "message": "Compute error.", "type": "server_error"}})
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        for c in ({"choices": [{"index": 0, "delta": {"role": "assistant", "content": None}}]},
                  {"choices": [{"index": 0, "delta": {"content": "Hello!"}}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                  {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}):
            self.wfile.write(("data: " + json.dumps(c) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
srv = ThreadingHTTPServer(("127.0.0.1", port), H)
print("ready", flush=True)
srv.serve_forever()
'''

STALE = ("0.00.154.987 I srv    load_model: loading model '/mnt/Stockage/Models/Qwen3.6-35B-A3B-UD-IQ4_XS.gguf'\n"
         "0.00.668.266 W ggml_backend_cuda_device_get_memory: cudaMemGetInfo failed (out of memory)\n")


def _port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _fake(tmp_path, port, mode="ok", n_ctx=40960):
    script = tmp_path / "fake_llama_server.py"
    script.write_text(FAKE)
    proc = subprocess.Popen([sys.executable, str(script), str(port), mode, str(n_ctx)],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    return proc


def _app(tmp_path, monkeypatch, port, start_server=False, read_timeout=None):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    cfg = load_config(str(tmp_path / "none.yaml"))
    if read_timeout is not None:
        cfg["model"]["read_timeout"] = read_timeout
    cfg["server"]["port"] = 8091                                   # NOT the external server's port, on purpose
    cfg["server"]["stop_others"] = []
    cfg["model"]["base_url"] = f"http://127.0.0.1:{port}/v1"       # only model.base_url points at it
    cfg["model"]["context_length"] = 66000                         # what the copied config said
    app = HermesApp(cfg, cwd=str(tmp_path), start_server=start_server)
    seen: list[str] = []
    orig = app._line
    app._line = lambda text, *a, **k: (seen.append(str(text)), orig(text, *a, **k))[1]
    return app, seen


async def _until(cond, timeout=10.0):
    for _ in range(int(timeout / 0.05)):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


def test_chat_works_and_uses_the_servers_model_and_context(tmp_path, monkeypatch):
    port = _port()
    proc = _fake(tmp_path, port, "ok", n_ctx=40960)
    try:
        async def go():
            app, seen = _app(tmp_path, monkeypatch, port)
            async with app.run_test(size=(140, 40)):
                assert await _until(lambda: any("Using the external server" in s for s in seen))
                line = next(s for s in seen if "Using the external server" in s)
                assert f"127.0.0.1:{port}" in line and "Qwen3.8-Flash-Next" in line and "40,960" in line
                assert app.cfg["model"]["context_length"] == 40960          # its context, not config's 66000
                assert app.served_model.startswith("Qwen3.8-Flash-Next")      # header shows the real model
                assert not any("Qwen3.6" in s for s in seen)
                await app.agent.run("Hi")
                answer = [m for m in app.agent.messages if m["role"] == "assistant"][-1]
                assert answer["content"] == "Hello!"
        asyncio.run(go())
    finally:
        proc.kill()
        proc.wait(5)


def test_a_500_is_the_servers_error_not_a_stale_qwen_log(tmp_path, monkeypatch):
    port = _port()
    proc = _fake(tmp_path, port, "error")
    try:
        async def go():
            app, seen = _app(tmp_path, monkeypatch, port)
            async with app.run_test(size=(140, 40)):
                app.server.logfile.write_text(STALE)            # left over from an old autostart
                assert await _until(lambda: app.server_ready.is_set())
                await app.agent.run("Hi")
                # _ev_error stores the raw text at once; wait for the diagnosis that replaces it
                assert await _until(lambda: "external server" in (app.last_error or ""))
                m = app.last_error
                assert "Qwen3.6" not in m and "loading model" not in m and "Last lines of" not in m
                assert "external server" in m and f"127.0.0.1:{port}" in m
        asyncio.run(go())
    finally:
        proc.kill()
        proc.wait(5)


def test_external_server_is_never_restarted_or_stopped(tmp_path, monkeypatch):
    """Worst case: an old pid file names the external server's own PID. /server restart, /server handoff,
    /vision and quitting must all leave it running."""
    port = _port()
    proc = _fake(tmp_path, port, "ok")
    try:
        async def go():
            app, seen = _app(tmp_path, monkeypatch, port)
            async with app.run_test(size=(140, 40)):
                app.server.pidfile.write_text(str(proc.pid))
                assert await _until(lambda: app.server_ready.is_set())
                for cmd in ("/server restart", "/server reset", "/server handoff", "/vision off", "/server"):
                    await app._command(cmd)
                await asyncio.sleep(1.0)
                assert proc.poll() is None, "the external server was stopped"
                assert any("does not restart, stop or hand it over" in s for s in seen)
                await app._stop_server_on_exit()
                await asyncio.sleep(0.5)
                assert proc.poll() is None, "quitting stopped the external server"
                assert app.exit_notes == []
        asyncio.run(go())
    finally:
        proc.kill()
        proc.wait(5)


def test_connects_when_the_server_starts_after_trismegistus(tmp_path, monkeypatch):
    port = _port()
    proc = None
    try:
        async def go():
            nonlocal proc
            app, seen = _app(tmp_path, monkeypatch, port)
            async with app.run_test(size=(140, 40)):
                assert await _until(lambda: any("No server answering" in s for s in seen))
                assert not app.server_ready.is_set()
                proc = _fake(tmp_path, port, "ok")
                assert await _until(lambda: app.server_ready.is_set(), timeout=8)
                assert any("Using the external server" in s for s in seen)
        asyncio.run(go())
    finally:
        if proc:
            proc.kill()
            proc.wait(5)


def test_too_small_context_is_flagged(tmp_path, monkeypatch):
    port = _port()
    proc = _fake(tmp_path, port, "ok", n_ctx=8192)
    try:
        async def go():
            app, seen = _app(tmp_path, monkeypatch, port)
            async with app.run_test(size=(140, 40)):
                assert await _until(lambda: any("only 8,192 tokens" in s for s in seen))
        asyncio.run(go())
    finally:
        proc.kill()
        proc.wait(5)


def test_managed_server_still_shows_its_own_log(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
        cfg = load_config(str(tmp_path / "none.yaml"))
        app = HermesApp(cfg, cwd=str(tmp_path), start_server=False)
        app.start_server = True                     # managed mode, without actually launching anything
        async with app.run_test(size=(120, 40)):
            app.server.logfile.write_text(STALE)
            app.server.health = lambda: asyncio.sleep(0, result="ready")
            app.server._memory_crash = lambda: False
            await app._diagnose_server('llama-server HTTP 500: {"error":{"message":"Compute error."}}')
            assert "Last lines of" in app.last_error and "loading model" in app.last_error
    asyncio.run(go())


def test_default_wait_is_an_hour(tmp_path, monkeypatch):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    from trismegistus.llm import LLM
    assert LLM(load_config(str(tmp_path / "none.yaml"))).read_timeout == 3600


@pytest.mark.parametrize("wait,works", [(1, False), (30, True), (0, True)])
def test_a_server_silent_while_reading_a_long_prompt(tmp_path, monkeypatch, wait, works):
    """InferSSD sends nothing until a long prompt is read: Trismegistus waits model.read_timeout (0 = always),
    and when that runs out says so plainly, not that the server crashed."""
    port = _port()
    proc = _fake(tmp_path, port, "slow")
    try:
        async def go():
            app, seen = _app(tmp_path, monkeypatch, port, read_timeout=wait)
            async with app.run_test(size=(140, 40)):
                assert await _until(lambda: app.server_ready.is_set())
                await app.agent.run("Hi")
                answers = [m for m in app.agent.messages if m["role"] == "assistant"]
                if works:
                    assert answers and answers[-1]["content"] == "Hello!"
                else:
                    assert not answers or not answers[-1].get("content")
                    assert await _until(lambda: "read_timeout" in (app.last_error or ""))
                    assert "crashed" not in app.last_error
        asyncio.run(go())
    finally:
        proc.kill()
        proc.wait(5)
