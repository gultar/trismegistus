"""Conversations: list, search, rename, delete, open; -r without an id, -c, --sessions, the quit hint."""
import asyncio
import json
import time

from trismegistus import agent as ag


def _save(home, sid, title, cwd, updated, ask="hello", answer="hi there"):
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": ask},
            {"role": "assistant", "content": answer}]
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    (home / "sessions" / f"{sid}.json").write_text(json.dumps(
        {"id": sid, "title": title, "cwd": str(cwd), "updated": updated, "messages": msgs}))


def _setup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(home))
    proj, other = tmp_path / "proj", tmp_path / "other"
    proj.mkdir()
    other.mkdir()
    now = time.time()
    _save(home, "20261101-100000-aaaa", "Alpha parser fix", proj, now - 300, "fix the parser", "Fixed the parser.")
    _save(home, "20261102-100000-bbbb", "Beta release notes", other, now - 200, "write notes", "Notes written.")
    _save(home, "20261103-100000-cccc", "Gamma tests", proj, now - 100, "add tests", "Tests added.")
    return home, proj, other


def test_list_rename_delete_latest(tmp_path, monkeypatch):
    home, proj, other = _setup(tmp_path, monkeypatch)
    ids = [s["id"] for s in ag.list_sessions()]
    assert ids == ["20261103-100000-cccc", "20261102-100000-bbbb", "20261101-100000-aaaa"]
    assert [s["id"] for s in ag.list_sessions(cwd=str(other))] == ["20261102-100000-bbbb"]
    first = ag.list_sessions()[2]
    assert first["first"] == "fix the parser" and first["last"] == "Fixed the parser." and first["turns"] == 1
    assert ag.latest_session(str(proj)) == "20261103-100000-cccc"
    assert ag.latest_session(str(tmp_path)) is None
    # renaming keeps the date and the place in the list
    assert ag.rename_session("20261101", "  Parser   work ")
    s = ag.list_sessions()[2]
    assert s["title"] == "Parser work" and s["id"] == "20261101-100000-aaaa"
    # deleting removes the file and its scratch folder; a prefix shared by several matches nothing
    (home / "scratch" / "20261102-100000-bbbb").mkdir(parents=True)
    assert not ag.delete_session("2026110")
    assert ag.delete_session("20261102-100000-bbbb")
    assert not (home / "scratch" / "20261102-100000-bbbb").exists()
    assert len(ag.list_sessions()) == 2 and ag.load_session("20261102") is None


def test_conversation_manager_in_the_tui(tmp_path, monkeypatch):
    """trismegistus -r (no id) opens the list; search, rename, delete with confirmation, open;
    the current conversation is marked and cannot be deleted."""
    from trismegistus.config import load_config
    from trismegistus.tui.app import PICK, HermesApp
    from trismegistus.tui.screens import SessionScreen
    from textual.widgets import Input
    home, proj, other = _setup(tmp_path, monkeypatch)

    async def wait_for(pilot, cond):
        for _ in range(60):
            await pilot.pause(0.05)
            if cond():
                return True
        return False

    async def go():
        app = HermesApp(load_config(str(tmp_path / "none.yaml")), cwd=str(proj), start_server=False, resume=PICK)
        async with app.run_test(size=(170, 45)) as pilot:
            assert await wait_for(pilot, lambda: isinstance(app.screen, SessionScreen))
            scr = app.screen
            assert await wait_for(pilot, lambda: len(scr.shown) == 3)
            await pilot.press(*"beta")
            assert [s["id"] for s in scr.shown] == ["20261102-100000-bbbb"]
            # rename it
            await pilot.press("ctrl+r")
            box = scr.query_one("#session-search", Input)
            assert box.value == "Beta release notes"
            box.value = "Release notes v2"
            await pilot.press("enter")
            await pilot.pause(0.1)
            assert ag.load_session("20261102-100000-bbbb")["title"] == "Release notes v2"
            assert box.value == "beta" and not scr.renaming
            # search again, delete Alpha: first Ctrl+D only asks
            box.value = ""
            await pilot.pause(0.1)
            box.value = "alpha"
            await pilot.pause(0.1)
            await pilot.press("ctrl+d")
            assert ag.load_session("20261101-100000-aaaa") is not None
            await pilot.press("escape")                        # cancels the delete, keeps the list open
            assert isinstance(app.screen, SessionScreen)
            await pilot.press("ctrl+d", "ctrl+d")
            assert ag.load_session("20261101-100000-aaaa") is None
            # this folder only: Gamma
            box.value = ""
            await pilot.pause(0.1)
            await pilot.press("ctrl+f")
            assert [s["id"] for s in scr.shown] == ["20261103-100000-cccc"]
            await pilot.press("enter")
            assert await wait_for(pilot, lambda: app.agent.session_id == "20261103-100000-cccc")
            assert app.agent.title == "Gamma tests"
            # Ctrl+R in the chat: the current one is marked and refuses deletion
            await pilot.press("ctrl+r")
            assert await wait_for(pilot, lambda: isinstance(app.screen, SessionScreen))
            scr = app.screen
            assert await wait_for(pilot, lambda: scr.shown)
            assert scr._label(scr.shown[0]).startswith("●")
            await pilot.press("ctrl+d", "ctrl+d")
            assert ag.load_session("20261103-100000-cccc") is not None
            await pilot.press("escape")
            assert not isinstance(app.screen, SessionScreen)
            # /rename renames the conversation you are in
            await app._command("/rename Gamma:   more tests")
            assert ag.load_session("20261103-100000-cccc")["title"] == "Gamma: more tests"
            assert app.agent.title == "Gamma: more tests"
            # opening another while Hermes works is refused
            app.agent.busy = True
            app._open_session("20261102-100000-bbbb")
            assert app.agent.session_id == "20261103-100000-cccc"
            app.agent.busy = False
    asyncio.run(go())


def test_command_line(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from trismegistus import __main__ as cli
    home, proj, other = _setup(tmp_path, monkeypatch)
    assert cli._print_sessions(str(proj)) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0].startswith("20261103-100000-cccc") and " * " in lines[0]
    assert "Beta release notes" in lines[1] and " * " not in lines[1]
    # quit hint only for a saved conversation
    cli._print_resume_hint(SimpleNamespace(agent=SimpleNamespace(session_id="20261103-100000-cccc", title="Gamma")))
    assert "trismegistus -r 20261103-100000-cccc" in capsys.readouterr().out
    cli._print_resume_hint(SimpleNamespace(agent=SimpleNamespace(session_id="20261109-000000-none", title="")))
    assert capsys.readouterr().out == ""
    # -c resumes the latest here; -r alone means "pick"
    seen = {}

    class FakeApp:
        def __init__(self, cfg, cwd, start_server, resume, telegram, headless):
            seen["resume"] = resume
            self.agent = None

        def run(self, **kw):
            pass
    monkeypatch.setattr("trismegistus.tui.app.HermesApp", FakeApp)
    monkeypatch.setattr(cli, "load_config", lambda p: _cfg(tmp_path))
    monkeypatch.setattr("trismegistus.rollback.snapshot_config", lambda p: None)
    cli.main(["-C", str(proj), "-c"])
    assert seen["resume"] == "20261103-100000-cccc"
    cli.main(["-C", str(proj), "-r"])
    assert seen["resume"] == "?"
    cli.main(["-C", str(tmp_path), "-c"])
    assert seen["resume"] is None and "starting a new one" in capsys.readouterr().out


def _cfg(tmp_path):
    from trismegistus.config import load_config
    return load_config(str(tmp_path / "none.yaml"))
