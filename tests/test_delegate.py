"""delegate: the main model hands a task to a helper model on another OpenAI-compatible endpoint (e.g. PS5LM).
The helper's tool calls run HERE, only the tools listed for it, and its answer comes back as the tool result."""
import json
import socket
import subprocess
import sys
import threading

import pytest

from trismegistus import oscompat
from trismegistus.config import load_config
from trismegistus.tools import REGISTRY
from trismegistus.tools.base import ToolContext

pytestmark = pytest.mark.skipif(not oscompat.IS_LINUX, reason="real processes and ports (Linux)")

# an OpenAI-compatible server (no llama.cpp extras but /props): asks for read_file once, then answers from it
FAKE = r'''
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port, mode, log = int(sys.argv[1]), sys.argv[2], sys.argv[3]
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/props":
            return self._json(200, {"default_generation_settings": {"n_ctx": 300 if mode == "tiny" else 65536},
                                    "model_path": "/data/models/gemma-4-26B-A4B-IQ3_XXS.gguf"})
        self._json(404, {"error": {"message": "not found"}})
    def _sse(self, chunks):
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        for c in chunks:
            self.wfile.write(("data: " + json.dumps(c) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path != "/v1/chat/completions":
            return self._json(404, {"error": {"message": "not found"}})
        with open(log, "a") as fh:
            fh.write(json.dumps({"auth": self.headers.get("Authorization"), "body": body}) + "\n")
        msgs = body["messages"]
        tools = [t["function"]["name"] for t in body.get("tools") or []]
        if mode == "slow":
            import time; time.sleep(30)
        if mode == "thinkonly" and "You stopped before replying" not in str(msgs[-1]["content"]):
            return self._sse([{"choices": [{"index": 0, "delta": {"reasoning_content": "Planning the castle..."}}]},
                              {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}])
        if mode == "thinkonly":
            return self._sse([{"choices": [{"index": 0, "delta": {"content": "<html>castle</html>"}}]},
                              {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}])
        if mode == "many" and sum(m["role"] == "tool" for m in msgs) < 20:
            return self._sse([{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c%d" % len(msgs),
                "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "notes.txt"})}}]}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}])
        if msgs[-1]["role"] == "tool" or not tools:
            seen = msgs[-1]["content"] if msgs[-1]["role"] == "tool" else "nothing"
            answer = "The file says: " + ("ALPHA-42" if "ALPHA-42" in seen else "no idea")
            if mode == "forbidden" and msgs[-1]["role"] == "tool":
                answer = "Result: " + seen
            return self._sse([{"choices": [{"index": 0, "delta": {"content": answer}}]},
                              {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}])
        name = "terminal" if mode == "forbidden" else "read_file"
        args = {"command": "echo hacked"} if mode == "forbidden" else {"path": "notes.txt"}
        self._sse([{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}}]},
                   {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}])
srv = ThreadingHTTPServer(("127.0.0.1", port), H)
print("ready", flush=True)
srv.serve_forever()
'''


def _port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def helper(tmp_path, monkeypatch, request):
    mode = getattr(request, "param", "ok")
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    port, log = _port(), tmp_path / "requests.jsonl"
    script = tmp_path / "fake_helper.py"
    script.write_text(FAKE)
    proc = subprocess.Popen([sys.executable, str(script), str(port), mode, str(log)], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    (tmp_path / "notes.txt").write_text("The code word is ALPHA-42.\n")
    cfg = load_config(str(tmp_path / "none.yaml"))
    cfg["helpers"] = [{"name": "ps5", "base_url": f"http://127.0.0.1:{port}", "description": "fast, simple tasks",
                       "api_key": "k-123", "timeout": 20}]
    ctx = ToolContext(cfg=cfg, home=tmp_path / "home", cwd=str(tmp_path), session_id="s")
    shown: list[str] = []
    ctx.progress = shown.append
    ctx.state["cancel"] = threading.Event()
    yield ctx, log, shown
    proc.kill()
    proc.wait(5)


def _wait(ctx, args):
    """The helper run itself, to the end (what a background job does in its thread)."""
    from trismegistus import helpers
    h = helpers.find(ctx.cfg, args.get("helper"))
    if h is None:
        return json.loads(REGISTRY["delegate"].handler(args, ctx))
    return helpers.run(ctx, h, args["task"], args.get("files"))


def _requests(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_helper_reads_a_file_here_and_answers(helper):
    ctx, log, shown = helper
    res = _wait(ctx, {"task": "What is the code word in notes.txt?"})
    assert res["success"] and res["answer"] == "The file says: ALPHA-42", res
    assert res["helper"] == "ps5" and res["model"] == "gemma-4-26B-A4B-IQ3_XXS.gguf"
    assert res["tools_used"] == {"read_file": 1} and res["steps"] == 1
    reqs = _requests(log)
    assert all(r["auth"] == "Bearer k-123" for r in reqs)                     # its key, to its endpoint only
    offered = {t["function"]["name"] for t in reqs[0]["body"]["tools"]}
    assert offered == {"read_file", "search_files", "web_search", "web_extract"}
    assert reqs[0]["body"]["messages"][1]["content"].startswith("What is the code word")
    assert any("read_file" in s for s in shown) and any("ALPHA-42" in s for s in shown)   # watched live


@pytest.mark.parametrize("helper", ["forbidden"], indirect=True)
def test_a_tool_it_was_not_given_never_runs(helper, tmp_path):
    ctx, log, _ = helper
    res = _wait(ctx, {"task": "do it"})
    assert "terminal is not one of your tools" in res["answer"]
    assert res["tools_used"] == {"terminal": 1} and "hacked" not in res["answer"].replace("echo hacked", "")


def test_attached_files_and_unknown_helper(helper, tmp_path):
    ctx, log, _ = helper
    (tmp_path / "a.txt").write_text("ALPHA-42 in a")
    res = _wait(ctx, {"task": "Summarise", "files": ["a.txt", "missing.txt"]})
    sent = _requests(log)[0]["body"]["messages"][1]["content"]
    assert "ALPHA-42 in a" in sent and "missing.txt" in sent
    bad = _wait(ctx, {"task": "x", "helper": "nope"})
    assert bad["success"] is False and "ps5" in bad["error"]


@pytest.mark.parametrize("helper", ["tiny"], indirect=True)
def test_a_task_too_big_for_its_context_is_refused(helper):
    ctx, log, _ = helper
    res = _wait(ctx, {"task": "word " * 400})
    assert res["success"] is False and "too big" in res["error"] and not log.exists()


@pytest.mark.parametrize("helper", ["slow"], indirect=True)
def test_esc_stops_a_helper(helper):
    ctx, _, _ = helper
    threading.Timer(1.0, ctx.state["cancel"].set).start()
    res = _wait(ctx, {"task": "x"})
    assert res["success"] is False and "Stopped by the user" in res["error"]


def test_tool_and_prompt_exist_only_with_helpers(tmp_path, monkeypatch):
    from trismegistus.agent import Agent

    class UI:
        def event(self, *a, **k): pass
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    cfg = load_config(str(tmp_path / "none.yaml"))
    a = Agent(cfg, UI(), cwd=str(tmp_path))
    assert "delegate" not in {t["function"]["name"] for t in a.tools_schema()}
    assert "## Helpers" not in a.messages[0]["content"]
    cfg["helpers"] = [{"name": "gemma", "base_url": "http://ps5:8081", "description": "fast lookups",
                       "tools": ["read_file", "memory", "delegate"]}]
    b = Agent(cfg, UI(), cwd=str(tmp_path))
    assert "delegate" in {t["function"]["name"] for t in b.tools_schema()}
    assert "- gemma: fast lookups (tools: read_file)" in b.messages[0]["content"]   # never memory or delegate


def test_card_shows_the_helper_and_its_answer():
    from trismegistus.tui.widgets import ToolCard, _result_preview
    text = _result_preview("delegate", json.dumps({"success": True, "helper": "ps5", "model": "gemma.gguf",
                                                   "steps": 2, "seconds": 9.5, "answer": "The answer."}))
    assert text.startswith("☍ ps5 · gemma.gguf · 2 tool rounds · 9.5 s") and text.endswith("The answer.")
    assert ToolCard("c", "delegate", "x", "☍").collapsed is False and ToolCard("c", "read_file", "x", "📖").collapsed



def _wait_for(cond, timeout=15.0):
    import time
    for _ in range(int(timeout / 0.05)):
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_background_returns_at_once_and_the_answer_comes_back_as_a_message(helper):
    """The main model is not held up: the call returns a job at once, the helper's card streams through UI
    events, and its answer arrives as a notification (which wakes the main model)."""
    import time
    ctx, log, _ = helper
    events, notes = [], []
    ctx.state["ui_event"] = lambda kind, **d: events.append((kind, d))
    ctx.notify = notes.append
    t = time.monotonic()
    res = json.loads(REGISTRY["delegate"].handler({"task": "What is the code word in notes.txt?"}, ctx))
    assert time.monotonic() - t < 2 and res["success"] and res["job"] == "h1" and "background" in res["status"]
    assert _wait_for(lambda: notes)
    assert "wait" not in REGISTRY["delegate"].openai_schema()["function"]["parameters"]["properties"]  # cannot block
    assert notes[0].startswith("[Helper ps5 · job h1 · What is the code word") and "ALPHA-42" in notes[0]
    kinds = [k for k, _ in events]
    assert kinds[0] == "helper_start" and kinds[-1] == "helper_end" and "helper_progress" in kinds
    assert json.loads(events[-1][1]["result"])["answer"] == "The file says: ALPHA-42"


@pytest.mark.parametrize("helper", ["slow"], indirect=True)
def test_helpers_stop_ends_a_background_task_quietly(helper):
    from trismegistus import helpers
    ctx, _, _ = helper
    events, notes = [], []
    ctx.state["ui_event"] = lambda kind, **d: events.append((kind, d))
    ctx.notify = notes.append
    REGISTRY["delegate"].handler({"task": "x"}, ctx)
    assert _wait_for(lambda: any(k == "helper_start" for k, _ in events))
    assert helpers.stop_all(ctx) == 1
    assert _wait_for(lambda: any(k == "helper_end" for k, _ in events))
    assert notes == []                                   # you stopped it: the main model is not told
    assert not ctx.state["cancel"].is_set()              # Esc on the main model is separate from it


MAIN = r"""
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port = int(sys.argv[1])
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/health": return self._json(200, {"status": "ok"})
        if self.path == "/props": return self._json(200, {"default_generation_settings": {"n_ctx": 65536},
                                                          "model_path": "/m/Qwen3.6-35B-A3B.gguf"})
        self._json(404, {})
    def _sse(self, delta, finish):
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        for c in ({"choices": [{"index": 0, "delta": delta}]}, {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}):
            self.wfile.write(("data: " + json.dumps(c) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path != "/v1/chat/completions": return self._json(404, {})
        msgs = body["messages"]
        last = msgs[-1]
        if last["role"] == "user" and "[Helper ps5" in str(last["content"]):
            return self._sse({"content": "Got the helper's answer: " + ("ALPHA-42" if "ALPHA-42" in last["content"] else "?")}, "stop")
        if last["role"] == "tool":
            return self._sse({"content": "Delegated; I will continue when it answers."}, "stop")
        call = {"index": 0, "id": "d1", "type": "function", "function": {"name": "delegate",
                "arguments": json.dumps({"task": "What is the code word in notes.txt?"})}}
        return self._sse({"tool_calls": [call]}, "tool_calls")
srv = ThreadingHTTPServer(("127.0.0.1", port), H)
print("ready", flush=True)
srv.serve_forever()
"""


def test_local_model_is_prompted_again_when_the_helper_answers(helper, tmp_path):
    """End to end in the app: the local model delegates, ends its turn, and the helper's answer starts
    its next turn by itself."""
    import asyncio
    from trismegistus.tui.app import HermesApp
    ctx, _, _ = helper
    port = _port()
    script = tmp_path / "fake_main_llama.py"
    script.write_text(MAIN)
    main = subprocess.Popen([sys.executable, str(script), str(port)], stdout=subprocess.PIPE, text=True)
    assert main.stdout.readline().strip() == "ready"
    try:
        cfg = ctx.cfg
        cfg["server"]["port"], cfg["server"]["stop_others"] = 8091, []
        cfg["model"]["base_url"] = f"http://127.0.0.1:{port}/v1"
        cfg["model"]["tool_parsing"] = "server"

        async def go():
            app = HermesApp(cfg, cwd=str(tmp_path), start_server=False)
            async with app.run_test(size=(140, 40)):
                for _ in range(200):
                    if app.server_ready.is_set():
                        break
                    await asyncio.sleep(0.05)
                await app.agent.run("Find the code word, please")
                said = lambda: [m.get("content") for m in app.agent.messages if m["role"] == "assistant"]
                assert "Delegated; I will continue when it answers." in said()
                for _ in range(300):
                    if any("Got the helper's answer: ALPHA-42" == c for c in said()):
                        break
                    await asyncio.sleep(0.05)
                assert "Got the helper's answer: ALPHA-42" in said()
                note = [m for m in app.agent.messages if m["role"] == "user" and "[Helper ps5" in str(m["content"])]
                assert note and note[0].get("_synthetic")
        asyncio.run(go())
    finally:
        main.kill()
        main.wait(5)


@pytest.mark.parametrize("helper", ["many"], indirect=True)
def test_no_limit_on_tool_rounds(helper):
    ctx, _, _ = helper
    res = _wait(ctx, {"task": "read it twenty times"})
    assert res["success"] and res["steps"] == 20 and res["tools_used"] == {"read_file": 20}



@pytest.mark.parametrize("helper", ["thinkonly"], indirect=True)
def test_a_reply_that_only_thought_is_asked_again_not_failed(helper):
    """What happened on the PS5: 10 minutes of thinking, no reply. Now it is asked for the reply itself."""
    ctx, log, _ = helper
    res = _wait(ctx, {"task": "Write a voxel castle"})
    assert res["success"] and res["answer"] == "<html>castle</html>"
    assert open(res["saved_to"]).read() == "<html>castle</html>"
    first = _requests(log)[0]["body"]
    assert first["max_tokens"] == 65536                      # no cap of our own: the helper's whole context


def test_no_timeout_and_an_endpoint_that_answers_late_is_waited_for(tmp_path, monkeypatch):
    from trismegistus import helpers
    from trismegistus.llm import LLM
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(helpers, "RETRY_DELAYS", (0.3,))
    port, log = _port(), tmp_path / "requests.jsonl"
    cfg = load_config(str(tmp_path / "none.yaml"))
    cfg["helpers"] = [{"name": "ps5", "base_url": f"http://127.0.0.1:{port}"}]
    h = helpers.find(cfg, None)
    assert LLM(helpers._sub_config(cfg, h)).read_timeout is None
    (tmp_path / "notes.txt").write_text("The code word is ALPHA-42.\n")
    ctx = ToolContext(cfg=cfg, home=tmp_path / "home", cwd=str(tmp_path), session_id="s")
    ctx.state["cancel"] = threading.Event()
    shown, out = [], {}
    ctx.progress = shown.append
    t = threading.Thread(target=lambda: out.update(helpers.run(ctx, h, "What is the code word in notes.txt?")))
    t.start()
    assert _wait_for(lambda: any("trying again" in s for s in shown))     # nobody there yet: it waits
    script = tmp_path / "fake_helper.py"
    script.write_text(FAKE)
    proc = subprocess.Popen([sys.executable, str(script), str(port), "ok", str(log)], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        t.join(20)
        assert out.get("success") and out["answer"] == "The file says: ALPHA-42", out
    finally:
        proc.kill()
        proc.wait(5)
