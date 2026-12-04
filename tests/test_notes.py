"""The model's own notebook (notes tool) and the project's todo list, across sessions."""
import asyncio
import json

from trismegistus.agent import Agent
from trismegistus.config import load_config
from trismegistus.llm import ToolCall, Turn
from trismegistus.tools import REGISTRY, notes


class UI:
    def event(self, *a, **k):
        pass


def _agent(tmp_path, monkeypatch, cwd=None):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    (proj / "Cargo.toml").write_text("[package]\nname='blog_os'\n")
    return Agent(load_config(str(tmp_path / "none.yaml")), UI(), cwd=str(cwd or proj)), proj


def _call(a, name, **args):
    c = ToolCall(id="n1", name=name, arguments=json.dumps(args))
    c.parsed = args
    return json.loads(a._run_tool_sync(c))


def test_add_update_remove_and_limits(tmp_path, monkeypatch):
    a, proj = _agent(tmp_path, monkeypatch)
    r = _call(a, "notes", text="Build with: cargo bootimage; run with qemu-system-x86_64 -drive format=raw,file=…")
    assert r["added"] == 1 and (proj / ".hermes" / "notes.md").is_file()
    _call(a, "notes", text="VGA buffer is at 0xb8000 (src/vga_buffer.rs:12)")
    assert _call(a, "notes", text="vga buffer is at 0xb8000 (src/vga_buffer.rs:12)")["note"] == "Already noted as [2]."
    _call(a, "notes", action="update", id=2, text="VGA buffer at 0xb8000, wrapped in Volatile (src/vga_buffer.rs:12)")
    _call(a, "notes", action="remove", id=1)
    listing = _call(a, "notes", action="list")["notes"]
    assert listing == "[2] VGA buffer at 0xb8000, wrapped in Volatile (src/vga_buffer.rs:12)"
    long_note = ("Decision: keep the GDT in a lazy_static because the TSS must live for the whole program; "
                 "the double-fault stack is 5 pages (src/gdt.rs:20-48). ") * 4        # ~580 characters
    assert _call(a, "notes", text=long_note)["added"] == 3                        # a real note fits now
    err = _call(a, "notes", text="x" * 4100)["error"]
    assert "Too long (4100 characters; a note holds up to 4000)" in err and "Split it" in err
    a.cfg["agent"]["note_chars"] = 5000                                           # and it is a setting
    assert _call(a, "notes", text="x" * 4100)["added"] == 4


def test_prompt_shows_newest_notes_whole_within_its_budget(tmp_path, monkeypatch):
    items = [{"id": i, "text": f"note {i} " + "detail " * 150, "date": ""} for i in range(1, 21)]  # ~1k chars each
    shown = notes.render(items, budget=6000)
    assert len(shown) < 8000
    assert shown.count("detail detail") >= 4 and "[20] note 20 " + "detail " * 10 in shown      # newest: whole
    assert "[1] note 1 detail" in shown and "…" in shown and "notes(action='list')" in shown       # oldest: shortened
    assert notes.render(items[:3], budget=6000) == notes.render(items[:3])                         # fits: unchanged


def test_notes_and_open_todos_come_back_next_session(tmp_path, monkeypatch):
    a, proj = _agent(tmp_path, monkeypatch)
    _call(a, "notes", text="Chapter 3 (VGA text mode) done; next: chapter 4, testing")
    _call(a, "todo_list", todos=[{"id": "1", "content": "Read chapter 4", "status": "in_progress"},
                                 {"id": "2", "content": "Add integration tests", "status": "pending"},
                                 {"id": "0", "content": "Chapter 3", "status": "completed"}])
    b, _ = _agent(tmp_path, monkeypatch)   # a new session in the same project
    prompt = b.messages[0]["content"]
    assert "# Your working notes for this project" in prompt and "next: chapter 4, testing" in prompt
    assert "- [in_progress] Read chapter 4" in prompt and "Chapter 3" not in prompt.split("Unfinished todo")[1]
    assert [t["content"] for t in b.ctx.state["todos"]][:2] == ["Read chapter 4", "Add integration tests"]


def test_finished_lists_do_not_come_back(tmp_path, monkeypatch):
    a, proj = _agent(tmp_path, monkeypatch)
    _call(a, "todo_list", todos=[{"id": "1", "content": "Done thing", "status": "completed"}])
    b, _ = _agent(tmp_path, monkeypatch)
    assert not b.ctx.state.get("todos") and "Unfinished todo" not in b.messages[0]["content"]


def test_notes_are_back_after_compaction(tmp_path, monkeypatch):
    a, proj = _agent(tmp_path, monkeypatch)
    a.cfg["agent"]["prune_old_outputs"] = False
    a.messages.append({"role": "user", "content": "go"})
    for i in range(12):
        a.messages.append({"role": "assistant", "content": f"step {i}", "tool_calls": [{"id": f"t{i}", "type": "function",
                           "function": {"name": "terminal", "arguments": "{\"command\": \"ls\"}"}}]})
        a.messages.append({"role": "tool", "tool_call_id": f"t{i}", "name": "terminal", "content": "y" * 6000})
    _call(a, "notes", text="The panic handler lives in src/main.rs:40")

    async def fake(messages, tools, **kw):
        return Turn(content="## Goal\n" + "summary " * 60)
    a.llm.stream = fake
    a.save = lambda: None
    assert asyncio.run(a.compact()) is True
    assert "The panic handler lives in src/main.rs:40" in a.messages[0]["content"]


def test_notes_stay_after_cd_and_compaction_in_a_plain_folder(tmp_path, monkeypatch):
    """A plain website folder (no .git, no package.json): the model cds into js/, then the context is
    compacted. The notes must still be there (they used to follow the current folder and vanish)."""
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    site = tmp_path / "inspiration_library"
    (site / "js").mkdir(parents=True)
    (site / "css").mkdir()
    (site / "index.html").write_text("<h1>hi</h1>")
    a = Agent(load_config(str(tmp_path / "none.yaml")), UI(), cwd=str(site))
    _call(a, "notes", text="Gallery grid lives in css/style.css (.grid); dark luxury palette, gold #c8a04a")
    _call(a, "terminal", command="cd js")                     # the model moves into a subfolder
    assert a.ctx.cwd.endswith("/js")
    assert "Gallery grid" in _call(a, "notes", action="list")["notes"]
    from trismegistus.prompts import build_system_prompt     # what a compaction rebuilds
    assert "Gallery grid" in build_system_prompt(a.cfg, a.ctx, a.memory)


def test_latest_notes_result_is_never_trimmed(tmp_path, monkeypatch):
    a, proj = _agent(tmp_path, monkeypatch)
    a.messages.append({"role": "user", "content": "go"})
    for i in range(3):
        cid = f"n{i}"
        a.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": cid, "type": "function",
                           "function": {"name": "notes", "arguments": "{}"}}]})
        a.messages.append({"role": "tool", "tool_call_id": cid, "name": "notes",
                           "content": json.dumps({"notes": f"[{i}] " + "important fact " * 200})})
    for i in range(14):   # lots of later output pushes the notes results out of the recent part
        a.messages.append({"role": "assistant", "content": f"Run {i}.", "tool_calls": [{"id": f"t{i}", "type": "function",
                           "function": {"name": "terminal", "arguments": '{"command": "make"}'}}]})
        a.messages.append({"role": "tool", "tool_call_id": f"t{i}", "name": "terminal", "content": "out " * 2000})
    limit, keep = a._limits(40000)
    a._prune(keep, limit)
    results = [m for m in a.messages if m.get("name") == "notes"]
    assert results[-1].get("_pruned") is None and "important fact" in results[-1]["content"]   # the latest: whole
    assert results[0].get("_pruned")                                                              # older ones: trimmed


def test_markdown_notes_keep_their_shape(tmp_path, monkeypatch):
    """What the model actually writes: a heading and a nested list. It must come back as written, a
    second version with the same heading must replace the first, and loose arguments must work."""
    a, proj = _agent(tmp_path, monkeypatch)
    arch = ("## trismegistus architecture (TUI)\n- Entry: `__main__.py` — argparse CLI\n"
            "- TUI: `tui/app.py` — Textual App\n  - Layout: HeaderBar, log, Sidebar\n")
    r = _call(a, "notes", action="add", text=arch)
    assert r["added"] == 1 and "\n- TUI: `tui/app.py`" in r["notes"] and "\n  - Layout" in r["notes"]
    longer = arch + "- Server: `server.py` — llama-server lifecycle\n" + "- detail line\n" * 60   # ~1.6k chars
    r = _call(a, "notes", action="add", text=longer)
    assert r["updated"] == 1 and r["count"] == 1 and "Server: `server.py`" in r["notes"]
    assert _call(a, "notes", action="add", text=longer)["note"] == "Already noted as [1]."
    r = _call(a, "notes", action="add", content="## Key interfaces\n- `event(kind, **data)`")   # 'content', not 'text'
    assert r["added"] == 2
    r = _call(a, "notes", action="update", id="[2]", note="## Key interfaces\n- `event`, `approve`, `clarify`")
    assert "`approve`" in r["notes"] and r["count"] == 2
    again = notes.read(proj / ".hermes" / "notes.md")                     # the file keeps the Markdown
    assert again[0]["text"].startswith("## trismegistus architecture (TUI)\n- Entry")


def test_older_one_line_notebooks_still_load(tmp_path, monkeypatch):
    a, proj = _agent(tmp_path, monkeypatch)
    f = proj / ".hermes" / "notes.md"
    f.parent.mkdir(parents=True)
    f.write_text("<!-- old header -->\n- [1] Build with cargo bootimage  _(2026-11-01)_\n- [3] VGA at 0xb8000\n")
    assert [n["id"] for n in notes.read(f)] == [1, 3]
    r = _call(a, "notes", action="add", text="New: tests run with cargo test")
    assert r["added"] == 4 and "[1] Build with cargo bootimage" in r["notes"]
    assert "<!-- note 1 · 2026-11-01 -->" in f.read_text()                  # rewritten in the new format
