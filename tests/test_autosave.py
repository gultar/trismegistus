"""Conversations are saved early and often: at the first message, during a long run, at compaction,
at quit and on SIGTERM; every save is atomic, and unfinished tool calls are marked, not lost."""
import asyncio
import json
import time

from trismegistus import agent as ag
from trismegistus.agent import Agent
from trismegistus.config import load_config
from trismegistus.llm import ToolCall, Turn


class UI:
    def __init__(self):
        self.events = []

    def event(self, kind, **data):
        self.events.append((kind, data))


def _agent(tmp_path, monkeypatch, **agent_cfg):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    cfg = load_config(str(tmp_path / "none.yaml"))
    cfg["agent"].update(agent_cfg)
    a = Agent(cfg, UI(), cwd=str(tmp_path))
    a.llm.vision = False
    a.llm.probe_vision = lambda: asyncio.sleep(0, result=False)
    return a


def _file(a):
    return a.home / "sessions" / f"{a.session_id}.json"


def test_empty_session_is_not_saved(tmp_path, monkeypatch):
    a = _agent(tmp_path, monkeypatch)
    assert a.save() is False and a.autosave(force=True) is False
    assert not _file(a).exists()
    assert ag.list_sessions() == []


def test_first_message_creates_the_file_before_the_model_answers(tmp_path, monkeypatch):
    a = _agent(tmp_path, monkeypatch)
    seen = []

    async def stream(messages, tools, **kw):
        seen.append(_file(a).exists() and json.loads(_file(a).read_text())["messages"][-1]["content"])
        return Turn(content="done")
    a.llm.stream = stream
    asyncio.run(a.run("build the thing"))
    assert seen and seen[0] and seen[0].startswith("build the thing")   # on disk while the model worked
    s = ag.list_sessions()
    assert [x["id"] for x in s] == [a.session_id] and s[0]["first"].startswith("build the thing")
    assert json.loads(_file(a).read_text())["messages"][-1]["content"] == "done"   # and at the end


def _tool_turns(n):
    for i in range(n):
        yield Turn(tool_calls=[ToolCall(id=f"t{i}", name="todo_list", arguments="{}", parsed={})])
    yield Turn(content="finished")


def test_long_run_is_saved_during_the_run(tmp_path, monkeypatch):
    """A turn that never ends (the 9-hour session lost at a power-off) is on disk anyway."""
    a = _agent(tmp_path, monkeypatch, autosave_seconds=0)   # 0 = every tool round
    turns = _tool_turns(5)
    on_disk = []

    async def stream(messages, tools, **kw):
        if _file(a).exists():
            on_disk.append(len(json.loads(_file(a).read_text())["messages"]))
        return next(turns)
    a.llm.stream = stream
    asyncio.run(a.run("loop a bit"))
    assert on_disk == sorted(on_disk) and len(set(on_disk)) == len(on_disk) == 6   # grew every round


def test_autosave_interval(tmp_path, monkeypatch):
    a = _agent(tmp_path, monkeypatch, autosave_seconds=60)
    a.messages.append({"role": "user", "content": "hi"})
    assert a.autosave() is True                 # never saved yet
    assert a.autosave() is False                # too soon
    a._last_save = time.monotonic() - 61
    assert a.autosave() is True
    assert a.autosave(force=True) is True       # forced: always


def test_unfinished_tool_calls_are_marked(tmp_path, monkeypatch):
    a = _agent(tmp_path, monkeypatch)
    a.messages += [{"role": "user", "content": "run the tests"},
                   {"role": "assistant", "content": "", "tool_calls": [
                       {"id": "a", "type": "function", "function": {"name": "terminal", "arguments": "{}"}},
                       {"id": "b", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                   {"role": "tool", "tool_call_id": "a", "name": "terminal", "content": "ok"}]
    assert a.save()
    msgs = json.loads(_file(a).read_text())["messages"]
    assert [m.get("tool_call_id") for m in msgs if m["role"] == "tool"] == ["a", "b"]
    assert "stopped before this tool call finished" in msgs[-1]["content"] and msgs[-1]["name"] == "read_file"
    assert len(a.messages) == 4                 # the live conversation is untouched
    b = _agent(tmp_path, monkeypatch)
    b.load(ag.load_session(a.session_id))      # resumes fine
    assert b.messages[-1]["tool_call_id"] == "b"


def test_save_is_atomic(tmp_path, monkeypatch):
    a = _agent(tmp_path, monkeypatch)
    a.messages.append({"role": "user", "content": "first"})
    assert a.save()
    before = _file(a).read_text()
    a.messages.append({"role": "assistant", "content": "x" * 1000})

    def boom(*args, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(ag.os, "replace", boom)
    assert a.autosave(force=True) is False      # never raises
    assert _file(a).read_text() == before       # the previous save is intact
    assert any("could not save" in d.get("text", "") for k, d in a.ui.events if k == "status")
    assert [p.name for p in (a.home / "sessions").glob("*.json")] == [_file(a).name]   # .tmp is not a session


def test_compaction_saves(tmp_path, monkeypatch):
    a = _agent(tmp_path, monkeypatch)
    a.messages.append({"role": "user", "content": "hi"})
    forced = []
    a.autosave = lambda force=False: forced.append(force) or True
    a.cfg["agent"]["prune_old_outputs"] = False

    async def summary(*args, **kw):
        return "summary"
    a._write_summary = summary
    for i in range(30):
        a.messages += [{"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": f"c{i}", "name": "terminal", "content": "z" * 4000}]
    a.cfg["model"]["context_length"] = 16000
    assert asyncio.run(a.compact("auto")) is True
    assert forced == [True]


def test_quit_and_sigterm_save_even_mid_turn(tmp_path, monkeypatch):
    """Ctrl+Q and SIGTERM (what systemd sends at a shutdown) write the conversation first thing,
    in the middle of a turn, before anything that could be cut short by a SIGKILL."""
    from trismegistus.tui.app import HermesApp
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    proj = tmp_path / "proj"
    proj.mkdir()

    async def go():
        app = HermesApp(load_config(str(tmp_path / "none.yaml")), cwd=str(proj), start_server=False)
        async with app.run_test(size=(120, 40)) as pilot:
            a = app.agent
            a.messages += [{"role": "user", "content": "deploy it"},
                           {"role": "assistant", "content": "", "tool_calls": [
                               {"id": "k", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]}]
            a.busy = False
            app._quit_on_signal.__func__   # the SIGTERM/SIGHUP handler exists
            p = a.home / "sessions" / f"{a.session_id}.json"
            assert not p.exists()
            app._save_at_exit()
            assert p.exists()
            p.unlink()
            calls = []
            app.run_worker = lambda coro, **kw: (calls.append(kw), coro.close())
            app._quit_on_signal()
            assert p.exists() and calls == [{"group": "quit"}]     # saved before the quit even starts
            msgs = json.loads(p.read_text())["messages"]
            assert msgs[-1]["tool_call_id"] == "k"
    asyncio.run(go())
