"""The ssh tool: one connection per machine, kept open, beside the local workspace.
The end-to-end tests need a real SSH server: TRISMEG_TEST_SSH = an ~/.ssh/config host (key login),
TRISMEG_TEST_SSH_PW = "host password" (password login). Skipped when not set."""
import asyncio
import json
import os
import subprocess
import time

import pytest

from trismegistus import remote
from trismegistus.agent import Agent
from trismegistus.config import load_config
from trismegistus.llm import ToolCall
from trismegistus.tools import REGISTRY
from trismegistus.tools.terminal import kill_all, ssh_workaround

HOST = os.environ.get("TRISMEG_TEST_SSH")
PW = os.environ.get("TRISMEG_TEST_SSH_PW")
server = pytest.mark.skipif(not HOST, reason="no test SSH host")
pwserver = pytest.mark.skipif(not PW, reason="no password test host")
posix = pytest.mark.skipif(os.name == "nt", reason="no shared ssh connections on Windows")


class UI:
    def __init__(self, answers=(), verdict="once"):
        self.answers, self.verdict, self.approved, self.boxes = list(answers), verdict, [], []

    def event(self, kind, **data):
        pass

    async def approve(self, command, reason):
        self.approved.append(command)
        return self.verdict

    async def clarify(self, questions):
        return []

    async def ask_secret(self, prompt, command):
        self.boxes.append((prompt, command))
        return self.answers.pop(0) if self.answers else (None, False)


async def _ssh_done(app):
    while any(w.group == "ssh" for w in app.workers):
        await asyncio.sleep(0.05)


def make(tmp_path, ui=None):
    a = Agent(load_config(str(tmp_path / "none.yaml")), ui or UI(), cwd=str(tmp_path))
    a.ctx.home = tmp_path / "home"
    a.ctx.home.mkdir(exist_ok=True)
    return a


def call(a, name, _n=[0], **args):
    _n[0] += 1

    async def go():
        a.loop = asyncio.get_running_loop()
        return await a._run_tools([ToolCall(id=f"s{_n[0]}", name=name, arguments=json.dumps(args), parsed=args)])
    return json.loads(asyncio.run(go())[0])


# ── without a server ────────────────────────────────────────────────────
HELPER = 'import pexpect\nchild = pexpect.spawn(\n    f"ssh -o PubkeyAuthentication=no {USER}@{HOST}",\n    timeout=5)\n'


def test_scripts_that_type_ssh_passwords_are_spotted(tmp_path):
    (tmp_path / "sub dir").mkdir()
    (tmp_path / "sub dir" / "helper.py").write_text(HELPER)
    (tmp_path / "app.py").write_text("import paramiko\nprint('ssh client')\n")
    cwd = str(tmp_path)
    for bad in ("sshpass -p x ssh a@b ls", "cd /tmp && sshpass -e ssh a@b",
                "cd 'sub dir' && python3 helper.py run 15 'echo hi' x", f"python3 '{tmp_path}/sub dir/helper.py' run",
                "python3 -c \"\nimport pexpect\nc = pexpect.spawn('ssh -v a@b', timeout=3)\n\""):
        assert ssh_workaround(bad, cwd), bad
    for fine in ("ssh a@b ls", "python3 app.py", "pacman -S sshpass", "grep -rn sshpass .", "python3 missing.py",
                 "cat ~/.ssh/config", "python3 -c \"import pexpect; pexpect.spawn('bash')\""):
        assert not ssh_workaround(fine, cwd), fine


@posix
def test_the_model_is_sent_to_the_ssh_tool_and_you_are_not(tmp_path):
    a = make(tmp_path)
    out = call(a, "terminal", command="echo ran; true || sshpass -p x ssh a@b")
    assert out["success"] is False and "ssh tool" in out["error"]
    mine = ToolCall(id="bang_1", name="terminal", arguments="", parsed={"command": "echo ran; true || sshpass -p x ssh a@b"})
    assert "ran" in json.loads(a._run_tool_sync(mine))["output"]


@posix
def test_a_refused_login_is_not_tried_again_until_you_write(tmp_path, monkeypatch):
    a, tries = make(tmp_path), []

    def no(ctx, host):
        tries.append(host)
        raise remote.LoginRefused("rejected the password twice")
    monkeypatch.setattr(remote, "open_link", no)
    for _ in range(5):
        out = call(a, "ssh", host="u@h", command="ls")
        assert out["success"] is False and "Do not retry" in out["error"]
    assert tries == ["u@h"]

    async def stop(*args, **kw):
        raise RuntimeError("no model here")
    monkeypatch.setattr(a, "_stream_turn", stop)
    try:
        asyncio.run(a.run("try again"))
    except Exception:
        pass
    call(a, "ssh", host="u@h", command="ls")
    assert tries == ["u@h", "u@h"]


@posix
def test_connecting_needs_your_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "open_link", lambda ctx, host: pytest.fail("connected without approval"))
    a = make(tmp_path, UI(verdict="deny"))
    assert "did not allow" in call(a, "ssh", host="u@h", command="ls")["error"]
    assert "give host" in call(a, "ssh", host="-oProxyCommand=x", command="ls")["error"]


@posix
def test_the_password_box_of_slash_ssh_takes_keys(tmp_path, monkeypatch):
    """/ssh used to wait for the login inside the input handler: the box was shown but frozen."""
    got = []

    def connect(ctx, target):
        got.append(ctx.ask_secret("u@h's password:", "ssh u@h"))
        raise remote.RemoteError("far enough")
    monkeypatch.setattr(remote, "connect", connect)

    async def go():
        from textual.widgets import Input
        from trismegistus.tui.app import HermesApp
        cfg = load_config(str(tmp_path / "none.yaml"))
        cfg["model"]["base_url"] = "http://127.0.0.1:9/v1"
        app = HermesApp(cfg, cwd=str(tmp_path), start_server=False)
        async with app.run_test() as pilot:
            box = app.query_one("#prompt")
            box.focus()
            box.text = "/ssh u@h"
            await pilot.press("enter")
            for _ in range(60):
                await pilot.pause(0.05)
                if type(app.screen).__name__ == "SecretScreen":
                    break
            assert type(app.screen).__name__ == "SecretScreen"
            await pilot.press("a", "b", "c")
            assert app.screen.query_one("#secret", Input).value == "abc"
            await pilot.press("enter")
            await _ssh_done(app)
    asyncio.run(asyncio.wait_for(go(), 60))
    assert got == [("abc", False)]


# ── against a real server ───────────────────────────────────────────────
@server
def test_commands_files_and_one_connection(tmp_path):
    a = make(tmp_path)
    try:
        out = call(a, "ssh", host=HOST, command="cd /tmp && export TRI_X='a b' && pwd")
        assert out["output"] == "/tmp" and out["cwd"] == "/tmp" and "Connected" in out["connection"]
        pid = remote.links(a.ctx)[HOST]
        master = subprocess.run(["ssh", "-O", "check", "-o", f"ControlPath={pid.control}", HOST], capture_output=True,
                                text=True).stderr
        out = call(a, "ssh", host=HOST, command="pwd; echo \"$TRI_X\" 'it''s' $((1+1)); exit 3")
        assert out["output"].splitlines() == ["/tmp", "a b its 2"] and out["exit_code"] == 3 and "connection" not in out
        assert subprocess.run(["ssh", "-O", "check", "-o", f"ControlPath={pid.control}", HOST], capture_output=True,
                              text=True).stderr == master                      # the same connection
        assert a.ui.approved == [f"ssh {HOST}"]
        # the workspace stays here
        assert call(a, "terminal", command="pwd")["output"] == str(tmp_path) and a.ctx.cwd == str(tmp_path)
        # files both ways, folders too; relative remote paths follow the remote cwd
        (tmp_path / "up dir").mkdir()
        (tmp_path / "up dir" / "f.txt").write_text("héllo")
        tag = f"tri-{time.time_ns()}"
        assert call(a, "ssh", host=HOST, action="upload", local="up dir", remote=tag)["exit_code"] == 0
        assert call(a, "ssh", host=HOST, command=f"cat {tag}/f.txt")["output"] == "héllo"
        assert call(a, "ssh", host=HOST, action="download", remote=f"/tmp/{tag}/f.txt", local="back.txt")["exit_code"] == 0
        assert (tmp_path / "back.txt").read_text() == "héllo"
        call(a, "ssh", host=HOST, command=f"rm -r /tmp/{tag}")
        # a risky command asks, like terminal's
        a.ui.verdict = "deny"
        assert "denied" in call(a, "ssh", host=HOST, command="rm -rf /tmp/nothing-here-x")["error"]
    finally:
        kill_all(a.ctx)
    assert not pid.alive() and not pid.control.exists()


@server
def test_timeout_and_background_stop_the_remote_process(tmp_path):
    a, mark = make(tmp_path), f"trisleep{time.time_ns()}"
    alive = f"pgrep -f {mark[:-1]}[{mark[-1]}] >/dev/null && echo yes || echo no"
    try:
        out = call(a, "ssh", host=HOST, command=f"bash -c 'exec -a {mark} sleep 50'", timeout=2)
        assert "Timed out" in out["error"] and call(a, "ssh", host=HOST, command=alive)["output"] == "no"
        bg = call(a, "ssh", host=HOST, command=f"bash -c 'exec -a {mark} sleep 50'", background=True)
        assert bg["status"] == "running" and call(a, "ssh", host=HOST, command=alive)["output"] == "yes"
        call(a, "process_manage", action="kill", session_id=bg["session_id"])
        time.sleep(1.5)
        assert call(a, "ssh", host=HOST, command=alive)["output"] == "no"
    finally:
        kill_all(a.ctx)


def _drop(a, host):
    link = remote.links(a.ctx)[host]
    err = subprocess.run(["ssh", "-O", "check", "-o", f"ControlPath={link.control}", host], capture_output=True, text=True).stderr
    os.kill(int(err.split("pid=")[1].split(")")[0]), 9)
    time.sleep(0.3)


@server
def test_a_dropped_connection_reopens_by_itself(tmp_path):
    a = make(tmp_path)
    try:
        call(a, "ssh", host=HOST, command="cd /usr && export KEPT=1")
        _drop(a, HOST)
        out = call(a, "ssh", host=HOST, command="pwd; echo $KEPT")
        assert out["output"].splitlines() == ["/usr", "1"] and "connection" in out
    finally:
        kill_all(a.ctx)


@pwserver
def test_password_typed_once_in_the_box(tmp_path):
    host, password = PW.split(" ", 1)
    a = make(tmp_path, UI(answers=[(password, True)]))
    try:
        for i in range(4):
            assert call(a, "ssh", host=host, command=f"echo {i}")["output"] == str(i)
        assert len(a.ui.boxes) == 1 and a.ui.boxes[0][1] == f"ssh {host}"
        _drop(a, host)                       # remembered (ticked): reopened without asking
        assert call(a, "ssh", host=host, command="echo back")["output"] == "back"
        assert len(a.ui.boxes) == 1
        assert a.ctx.state["askpass"].remembered is None        # never offered to sudo
        assert password not in json.dumps(a.messages)
    finally:
        kill_all(a.ctx)


@pwserver
def test_wrong_password_stops_after_two(tmp_path):
    host, password = PW.split(" ", 1)
    a = make(tmp_path, UI(answers=[("wrong", True), ("wrong2", False), ("wrong3", False)]))
    for _ in range(4):
        out = call(a, "ssh", host=host, command="ls")
        assert "locked" in out["error"] and "Do not retry" in out["error"]
    assert len(a.ui.boxes) == 2 and "rejected" in a.ui.boxes[1][1]
    a.ctx.state.pop("ssh_refused")
    a.ui.answers = [("wrong", False), (password, False)]
    assert call(a, "ssh", host=host, command="echo ok")["output"] == "ok"      # right the second time
    kill_all(a.ctx)
    b = make(tmp_path, UI())                                                    # the box cancelled
    assert "cancelled" in call(b, "ssh", host=host, command="ls")["error"] and len(b.ui.boxes) == 1
    kill_all(b.ctx)


def test_registered():
    assert "ssh" in REGISTRY and "password" not in REGISTRY["ssh"].schema["parameters"]["properties"]
