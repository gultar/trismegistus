"""/ssh end to end against a real SSH server: set TRISMEG_TEST_SSH to an ~/.ssh/config host (key login,
user with a ~/proj folder) and TRISMEG_TEST_SSH_PW to "host password" for the password test.
Skipped when not set."""
import asyncio
import json
import os
import time

import pytest

from trismegistus import remote
from trismegistus.agent import Agent
from trismegistus.config import load_config
from trismegistus.llm import ToolCall

HOST = os.environ.get("TRISMEG_TEST_SSH")
pytestmark = pytest.mark.skipif(not HOST or remote.missing_tools() is not None, reason="no test SSH host / sshfs")


class UI:
    def __init__(self, password=None, verdict="once"):
        self.events, self.password, self.verdict, self.asked = [], password, verdict, []

    def event(self, kind, **data):
        self.events.append((kind, data))

    async def approve(self, command, reason):
        self.asked.append(command)
        return self.verdict

    async def clarify(self, questions):
        return []

    async def ask_secret(self, prompt, command):
        self.asked.append(prompt)
        return self.password, False


async def _ssh_done(app):
    while any(w.group == "ssh" for w in app.workers):
        await asyncio.sleep(0.05)


def _call(name, args, n=[0]):
    n[0] += 1
    return ToolCall(id=f"c{n[0]}", name=name, arguments=json.dumps(args), parsed=args)


@pytest.fixture
def agent(tmp_path):
    cfg = load_config(str(tmp_path / "none.yaml"))
    a = Agent(cfg, UI(), cwd=str(tmp_path))
    yield a
    if remote.active(a.ctx):
        remote.disconnect(a.ctx)


def run(a, name, args):
    """One tool call the way the model makes it: checks, remote path display."""
    [out] = asyncio.run(a._run_tools([_call(name, args)]))
    return json.loads(out)


def test_connect_work_and_disconnect(agent, tmp_path):
    a = agent
    link = remote.connect(a.ctx, f"{HOST}:proj")
    home = link.home
    assert os.path.ismount(link.mount) and a.ctx.cwd.startswith(str(link.mount))
    reset = ("mkdir -p src && rm -f made-here.txt && echo 'TODO: remote marker' > notes.txt && "
             "printf '%s\\n' 'def hello():' '    return \"hi from remote\"' > src/app.py")
    run(a, "terminal", {"command": reset})
    # terminal runs there, in the remote folder; cd and exports persist
    out = run(a, "terminal", {"command": "pwd; whoami; hostname"})
    assert out["output"].splitlines()[0] == f"{home}/proj" and out["cwd"] == f"{home}/proj"
    run(a, "terminal", {"command": "cd src && export TRISMEG_X=42"})
    out = run(a, "terminal", {"command": "pwd; echo $TRISMEG_X"})
    assert out["output"].splitlines() == [f"{home}/proj/src", "42"]
    assert a.ctx.cwd == str(link.mount) + f"{home}/proj/src"
    run(a, "terminal", {"command": "cd .."})
    # files: relative, absolute remote and ~ paths; the model sees remote paths only
    out = run(a, "read_file", {"path": "src/app.py"})
    assert "hi from remote" in out["content"] and out["path"] == f"{home}/proj/src/app.py"
    assert str(link.mount) not in json.dumps(out)
    out = run(a, "read_file", {"path": "~/proj/notes.txt"})
    assert "remote marker" in out["content"]
    out = run(a, "write_file", {"path": f"{home}/proj/made-here.txt", "content": "written by trismeg\n"})
    assert out.get("success", True) is not False, out
    out = run(a, "terminal", {"command": "cat made-here.txt"})
    assert out["output"] == "written by trismeg"
    out = run(a, "patch", {"path": "src/app.py", "old_string": "hi from remote", "new_string": "hi, patched"})
    assert out.get("success", True) is not False, out
    assert "hi, patched" in run(a, "terminal", {"command": "cat src/app.py"})["output"]
    # search_files: ripgrep on the remote, paths shown as the remote's
    out = run(a, "search_files", {"pattern": "remote marker"})
    assert f"{home}/proj/notes.txt" in out["matches"]
    out = run(a, "search_files", {"pattern": "*.py", "target": "files"})
    assert f"{home}/proj/src/app.py" in out["files"]
    # what the model is sent: remote paths, and the remote environment in the system prompt
    wire = a._wire_messages()
    assert "REMOTE MACHINE over SSH" in wire[0]["content"] and str(link.mount) not in json.dumps(wire)
    # foreground timeout and background kill stop the process on the remote machine
    marker = f"trismegsleep{int(time.time())}"
    out = run(a, "terminal", {"command": f"bash -c 'exec -a {marker} sleep 60'", "timeout": 3})
    assert "Timed out" in out["error"]
    out = run(a, "terminal", {"command": f"pgrep -f {marker[:-1]}[{marker[-1]}] || echo none"})
    assert out["output"].strip() == "none"
    bg = run(a, "terminal", {"command": f"bash -c 'exec -a {marker}b sleep 60'", "background": True})
    out = run(a, "terminal", {"command": f"pgrep -f {marker}[b] >/dev/null && echo running"})
    assert out["output"].strip() == "running"
    run(a, "process_manage", {"action": "kill", "session_id": bg["session_id"]})
    time.sleep(1.5)
    out = run(a, "terminal", {"command": f"pgrep -f {marker}[b] || echo none"})
    assert out["output"].strip() == "none"
    # disconnect: back home, unmounted, connection closed
    msg = remote.disconnect(a.ctx)
    assert "Back in" in msg and a.ctx.cwd == str(tmp_path) and not os.path.ismount(link.mount)
    assert not link.alive()
    out = run(a, "terminal", {"command": "pwd"})
    assert out["output"] == str(tmp_path)
    assert "REMOTE MACHINE" not in a._wire_messages()[0]["content"]


def test_remote_tool_needs_approval(tmp_path):
    cfg = load_config(str(tmp_path / "none.yaml"))
    a = Agent(cfg, UI(verdict="deny"), cwd=str(tmp_path))
    a.ctx.approve = lambda c, r: "deny"
    out = json.loads(a._run_tool_sync(_call("remote", {"action": "connect", "target": HOST})))
    assert out["success"] is False and remote.active(a.ctx) is None
    a.ctx.approve = lambda c, r: "once"
    out = json.loads(a._run_tool_sync(_call("remote", {"action": "connect", "target": f"{HOST}:proj"})))
    try:
        assert out["cwd"].endswith("/proj") and remote.active(a.ctx) is not None
        assert json.loads(a._run_tool_sync(_call("remote", {"action": "status"})))["alive"] is True
    finally:
        a._run_tool_sync(_call("remote", {"action": "disconnect"}))
    assert remote.active(a.ctx) is None


@pytest.mark.skipif(not os.environ.get("TRISMEG_TEST_SSH_PW"), reason="no password test host")
def test_password_goes_through_the_masked_box(tmp_path):
    host, password = os.environ["TRISMEG_TEST_SSH_PW"].split(" ", 1)
    cfg = load_config(str(tmp_path / "none.yaml"))
    ui = UI(password=password)
    a = Agent(cfg, ui, cwd=str(tmp_path))

    async def go():
        a.loop = asyncio.get_running_loop()
        return await asyncio.to_thread(remote.connect, a.ctx, host)
    link = asyncio.run(go())
    try:
        assert link.alive() and any("password" in str(p).lower() for p in ui.asked)
    finally:
        remote.disconnect(a.ctx)


def test_missing_folder_fails_cleanly(agent):
    with pytest.raises(remote.RemoteError, match="No folder"):
        remote.connect(agent.ctx, f"{HOST}:/nonexistent-folder-xyz")
    assert remote.active(agent.ctx) is None


def test_ssh_command_in_the_tui(tmp_path, monkeypatch):
    async def go():
        from trismegistus.tui.app import HermesApp
        cfg = load_config(str(tmp_path / "none.yaml"))
        cfg["model"]["base_url"] = "http://127.0.0.1:9/v1"
        app = HermesApp(cfg, cwd=str(tmp_path), start_server=False)
        lines = []
        async with app.run_test() as pilot:
            orig = app._line
            monkeypatch.setattr(app, "_line", lambda text, tone="info": (lines.append(text), orig(text, tone)))
            await app._command(f"/ssh {HOST}:proj")
            await _ssh_done(app)
            await pilot.pause()
            assert remote.active(app.agent.ctx) is not None and any("Connected to" in ln for ln in lines)
            assert remote.header_cwd(app.agent.ctx).endswith("/proj")
            assert "REMOTE MACHINE" in app.agent.messages[0]["content"]
            await app._command("/ssh status")
            await _ssh_done(app)
            assert any("connection up" in ln for ln in lines)
            await app._command("/ssh off")
            await _ssh_done(app)
            await pilot.pause()
            assert remote.active(app.agent.ctx) is None and app.agent.ctx.cwd == str(tmp_path)
            assert "REMOTE MACHINE" not in app.agent.messages[0]["content"]
    asyncio.run(go())
