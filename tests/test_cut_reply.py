"""A reply that hits the length limit in the middle of a tool call: the lines already written are kept, and
the conversation stays usable (llama-server refuses a history with one unfinished call: HTTP 500)."""
import asyncio
import json

import httpx
import pytest

from trismegistus.agent import Agent
from trismegistus.config import load_config
from trismegistus.llm import repair_cut_json, valid_history

LINES = [f'const a{i} = "x\\y"; // 里 😀 {i}' for i in range(200)]
FULL = "\n".join(LINES) + "\n"


class UI:
    def event(self, kind, **data):
        if kind == "error":
            raise AssertionError(data)


class Server:
    """Behaves like llama-server: refuses unfinished arguments in the history, streams the given replies."""

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def __call__(self, request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        body = json.loads(request.content)
        self.seen.append(body)
        for m in body["messages"]:
            for tc in m.get("tool_calls") or []:
                try:
                    assert isinstance(json.loads(tc["function"]["arguments"]), dict)
                except (ValueError, AssertionError):
                    return httpx.Response(500, text="Failed to parse tool call arguments as JSON")
        delta, finish = self.replies.pop(0)
        chunks = [{"choices": [{"delta": delta}]}, {"choices": [{"delta": {}, "finish_reason": finish}]}]
        return httpx.Response(200, text="".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n")


def _call(name, arguments):
    return {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": name, "arguments": arguments}}]}


def _agent(tmp_path, monkeypatch, server):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    cfg = load_config(str(tmp_path / "none.yaml"))
    cfg["agent"]["approvals"] = "off"
    a = Agent(cfg, UI(), cwd=str(tmp_path))
    a.llm.vision = False
    a.llm.probe_vision = lambda: asyncio.sleep(0, result=False)
    a.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return a


def _last_result(server):
    return json.loads([m for m in server.seen[-1]["messages"] if m["role"] == "tool"][-1]["content"])


@pytest.mark.parametrize("ascii_", [True, False])
def test_cut_write_is_saved_and_the_model_continues(tmp_path, monkeypatch, ascii_):
    raw = json.dumps({"path": "page.js", "content": FULL}, ensure_ascii=ascii_)
    rest = "// the end\n"
    cut = raw[:len(raw) // 2]
    n = json.loads(cut[cut.index('"content": ') + 11:cut.rindex("\\n")] + '"').count("\n") + 1
    server = Server((_call("write_file", cut), "length"),
                    (_call("patch", json.dumps({"path": "page.js", "start_line": n + 1, "end_line": n,
                                                "new_string": rest})), "tool_calls"),
                    ({"content": "done"}, "stop"))
    a = _agent(tmp_path, monkeypatch, server)
    asyncio.run(a.run("write the page"))
    results = [json.loads(m["content"]) for m in a.messages if m["role"] == "tool"]
    assert results[0]["incomplete"] and results[0]["lines"] == n and f"start_line={n + 1}" in results[0]["note"]
    assert (tmp_path / "page.js").read_text() == "\n".join(LINES[:n]) + "\n" + rest   # only whole lines, then the rest
    assert a.messages[-1]["content"] == "done"


def test_cut_write_in_text_format(tmp_path, monkeypatch):
    text = "<tool_call>\n<function=write_file>\n<parameter=path>\npage.js\n</parameter>\n<parameter=content>\n" + FULL[:3000]
    server = Server(({"content": text}, "length"), ({"content": "done"}, "stop"))
    a = _agent(tmp_path, monkeypatch, server)
    asyncio.run(a.run("write the page"))
    saved = (tmp_path / "page.js").read_text()
    assert FULL.startswith(saved) and saved.count("\n") > 20 and _last_result(server)["incomplete"]


def test_existing_file_is_not_replaced_by_half_of_its_new_version(tmp_path, monkeypatch):
    (tmp_path / "page.js").write_text("old\n")
    raw = json.dumps({"path": "page.js", "content": FULL})
    server = Server((_call("write_file", raw[:-500]), "length"), ({"content": "done"}, "stop"))
    a = _agent(tmp_path, monkeypatch, server)
    asyncio.run(a.run("rewrite the page"))
    assert (tmp_path / "page.js").read_text() == "old\n"
    assert FULL.startswith((tmp_path / "page.js.part1").read_text())
    assert "unchanged" in _last_result(server)["note"]


def test_other_cut_calls_are_not_run_and_the_history_stays_valid(tmp_path, monkeypatch):
    server = Server((_call("terminal", '{"command": "touch ran; rm -rf'), "length"), ({"content": "done"}, "stop"))
    a = _agent(tmp_path, monkeypatch, server)
    asyncio.run(a.run("go"))
    assert not (tmp_path / "ran").exists() and a.messages[-1]["content"] == "done"


def test_a_session_already_stuck_works_again():
    raw = '{"path": "/p/index.html", "content": "<html>\\nline'
    old = [{"role": "user", "content": "x"},
           {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
               "name": "write_file", "arguments": raw}}]}]
    new = valid_history(old)
    assert json.loads(new[1]["tool_calls"][0]["function"]["arguments"]) == {"path": "/p/index.html", "content": "<html>\nline"}
    assert old[1]["tool_calls"][0]["function"]["arguments"] == raw       # the saved session itself is not changed


def test_repair_at_every_cut_point():
    whole = {"path": "a.html", "n": [1, {"k": "v"}], "content": 'é "q" \\ \n 😀 end'}
    for ascii_ in (True, False):
        raw = json.dumps(whole, ensure_ascii=ascii_)
        for i in range(len(raw) + 1):
            got = repair_cut_json(raw[:i])
            assert isinstance(got, dict)
            json.dumps(got, ensure_ascii=False).encode()
            if "content" in got:
                assert got["path"] == "a.html" and whole["content"].startswith(got["content"])
