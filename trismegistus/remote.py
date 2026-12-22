"""Work on a remote machine over SSH: while connected, the remote machine IS the workspace.

/ssh user@host[:path] (or the model's remote tool, after you approve) opens one SSH connection and
keeps it open; everything then happens on that machine:
- terminal and background processes run there, in its working directory (cd persists, like locally);
- read_file, write_file, patch, search_files, plans, project notes… use its files, through an sshfs
  mount of its filesystem at ~/.trismegistus/mnt/<host> (search_files runs ripgrep on the remote
  when it has it);
- the model only ever sees the remote machine's own paths (/home/ubuntu/app.py), never the mount.
/ssh off (or quitting) unmounts and closes the connection; you are back where you were.

The model's ssh tool (tools/ssh_tool.py) uses the same kind of connection without moving the
workspace: open_link() keeps one connection per machine, opened on first use and reopened if it drops.

Login: your SSH keys and ~/.ssh/config work as usual. A password or key passphrase is asked in
Trismegistus's masked password box (it never reaches the model). New host keys are accepted on first
use; a changed one is refused. Needs ssh and sshfs here (Linux/macOS), bash and base64 on the remote.
Limit: sudo on the remote cannot ask for a password (use NOPASSWD, or run it yourself)."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

TOKEN = re.compile(r"trismeg-([0-9a-f]{12})")
_LINKS: dict[str, "Link"] = {}          # by control socket, so a kill from anywhere finds its link
_lock = threading.Lock()


class RemoteError(Exception):
    pass


def _b64_script(script: str, shell: str = "bash", tag: str = "") -> str:
    """A command line any login shell (bash, zsh, fish, sh) runs as *script* in *shell*: the script
    travels base64-encoded, so nothing in it is ever parsed by the remote login shell."""
    b64 = base64.b64encode(script.encode()).decode()
    return f"exec {shell} -c 'eval \"$(printf %s {b64} | base64 -d)\"'" + (f" {tag}" if tag else "")


def _strip_mount(text: str, m: str) -> str:
    """Mount paths (…/mnt/host/home/u/x) as the remote machine's own (/home/u/x)."""
    out = text.replace(m + "/", "/")
    return re.sub(re.escape(m) + r"(?![\w./-])", "/", out)


class Link:
    def __init__(self, target: str, host: str, path: str, control: Path, mount: Path):
        self.target, self.host, self.path = target, host, path
        self.control, self.mount = control, mount
        self.home = "/"
        self.info: dict[str, str] = {}
        self.rg: Optional[str] = None
        self.saved_cwd = ""
        self.saved_start = ""
        self.cwd = ""                      # ssh tool: the working directory over there

    # ── ssh ──────────────────────────────────────────────────────────────
    def ssh(self, *extra: str) -> list[str]:
        return ["ssh", "-o", f"ControlPath={self.control}", "-o", "ControlMaster=no", "-o", "BatchMode=yes",
                "-o", "LogLevel=ERROR", *extra, self.host]

    def run(self, script: str, timeout: float = 30) -> subprocess.CompletedProcess:
        return subprocess.run(self.ssh() + [_b64_script(script, "sh")], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)

    def alive(self) -> bool:
        r = subprocess.run(["ssh", "-o", f"ControlPath={self.control}", "-O", "check", self.host],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return r.returncode == 0

    # ── paths ────────────────────────────────────────────────────────────
    def to_remote(self, local) -> str:
        m, s = str(self.mount), str(local)
        if s == m:
            return "/"
        if s.startswith(m + "/"):
            return s[len(m):]
        return s

    def to_local(self, remote: str) -> Path:
        return self.mount / str(remote).lstrip("/")

    def display(self, text: str) -> str:
        m = str(self.mount)
        return _strip_mount(text, m) if m in text else text

    # ── commands ─────────────────────────────────────────────────────────
    def argv(self, ctx, command: str, workdir: Optional[str], persist: bool) -> list[str]:
        return self._command(ctx.session_id, command, self.to_remote(workdir or ctx.cwd), persist)

    def tool_argv(self, ctx, command: str, persist: bool) -> list[str]:
        """For the ssh tool: in the directory the last command left, with what it exported."""
        return self._command(ctx.session_id + "-ssh", command, self.cwd or self.home, persist)

    def tool_cwd(self, ctx) -> str:
        try:
            r = self.run(f'cat "$HOME/.cache/trismegistus/{ctx.session_id}-ssh/cwd" 2>/dev/null', timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return self.cwd
        last = (r.stdout or "").strip().splitlines()[-1:] if r.returncode == 0 else []
        if last and last[0].startswith("/"):
            self.cwd = last[0]
        return self.cwd

    def _command(self, session: str, command: str, start: str, persist: bool) -> list[str]:
        token = uuid.uuid4().hex[:12]
        q = shlex.quote
        lines = [
            f'd="$HOME/.cache/trismegistus/{session}"',
            'mkdir -p "$d" 2>/dev/null; chmod 700 "$d" 2>/dev/null',
            f"cd {q(start)} 2>/dev/null || cd ~",
            '[ -f "$d/env.sh" ] && source "$d/env.sh" >/dev/null 2>&1',
            f"cd {q(start)} 2>/dev/null",
            "export PAGER=cat GIT_PAGER=cat TERM=dumb NO_COLOR=1 GIT_TERMINAL_PROMPT=0 DEBIAN_FRONTEND=noninteractive",
            f"cat > \"$d/cmd-{token}.sh\" <<'__TRISMEG_{token}__'",
            command.rstrip("\n"),
            f"__TRISMEG_{token}__",
            f'source "$d/cmd-{token}.sh"',
            "__hl_rc=$?",
            f'rm -f "$d/cmd-{token}.sh"',
        ]
        if persist:
            lines += ['printf \'%s\\n\' "$PWD" > "$d/cwd"', 'export -p > "$d/env.sh" 2>/dev/null']
        lines.append("exit $__hl_rc")
        return self.ssh() + [_b64_script("\n".join(lines) + "\n", "bash", f"trismeg-{token}")]

    def sync_cwd(self, ctx, session_dir: Path) -> None:
        """After a command that may have run cd: the remote working directory, as its mount path, where
        run_foreground reads the cwd from."""
        try:
            r = self.run(f'cat "$HOME/.cache/trismegistus/{ctx.session_id}/cwd" 2>/dev/null', timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return
        remote_cwd = (r.stdout or "").strip().splitlines()[-1:] if r.returncode == 0 else []
        if remote_cwd and remote_cwd[0].startswith("/"):
            (session_dir / "cwd").write_text(str(self.to_local(remote_cwd[0])) + "\n", encoding="utf-8")

    def kill(self, token: str) -> None:
        """Stop a command started on the remote machine, with everything it started."""
        pattern = f"trismeg-[{token[0]}]{token[1:]}"
        script = (f"p=$(pgrep -f '{pattern}' | head -n 1)\n"
                  '[ -z "$p" ] && exit 0\n'
                  'kill -TERM -- -"$p" 2>/dev/null || { pkill -TERM -P "$p"; kill -TERM "$p"; } 2>/dev/null\n'
                  "sleep 1\n"
                  'kill -KILL -- -"$p" 2>/dev/null || { pkill -KILL -P "$p"; kill -KILL "$p"; } 2>/dev/null\n'
                  "exit 0\n")
        try:
            self.run(script, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def environment_block(self, cfg, ctx) -> str:
        info = self.info
        lines = [
            f"REMOTE MACHINE over SSH: {self.target} — {info.get('os') or 'Linux'} ({info.get('uname', '')}). "
            "Every tool works ON THAT MACHINE: terminal commands run there, read_file / write_file / patch / "
            "search_files read and change its files. Use its paths (like the ones below); nothing on the "
            "user's own computer is reachable, except Trismegistus's saved outputs that tool results point to.",
            "Shell: bash on the remote machine. sudo cannot ask for a password there: if it needs one, tell the "
            "user to run that command.",
            f"Remote home directory: {self.home}",
            f"Current working directory: {self.to_remote(ctx.cwd)}",
            "Scratch directory: /tmp on the remote machine (or a folder in the project).",
            f"Model: {cfg.get_path('model.name')} running locally through llama.cpp, "
            f"{cfg.get_path('model.context_length')} token context window.",
        ]
        return "# Hermes runtime environment\n\n" + "\n".join(lines) + "\n\n<!-- End Hermes runtime environment -->"


# ── state ────────────────────────────────────────────────────────────────
def active(ctx) -> Optional[Link]:
    return ctx.state.get("remote") if ctx is not None else None


def display(ctx, text):
    link = active(ctx)
    return link.display(text) if link is not None and isinstance(text, str) else text


def wire(agent, messages: list[dict]) -> list[dict]:
    """What is sent to the model: the system prompt rebuilt after a connect/disconnect, and mount paths
    shown as the remote machine's paths."""
    if agent.ctx.state.pop("remote_rebuild", False):
        from .prompts import build_system_prompt
        agent.messages[0]["content"] = build_system_prompt(agent.cfg, agent.ctx, agent.memory)
        if messages and messages[0].get("role") == "system":
            messages[0] = {**messages[0], "content": agent.messages[0]["content"]}
    link = active(agent.ctx)
    if link is None:
        return messages
    out = []
    for m in messages:
        w = dict(m)
        c = w.get("content")
        if isinstance(c, str):
            w["content"] = link.display(c)
        elif isinstance(c, list):
            w["content"] = [{**p, "text": link.display(p["text"])} if isinstance(p, dict) and
                            isinstance(p.get("text"), str) else p for p in c]
        if w.get("tool_calls"):
            w["tool_calls"] = [{**tc, "function": {**tc["function"],
                                                   "arguments": link.display(tc["function"].get("arguments", ""))}}
                               for tc in w["tool_calls"]]
        out.append(w)
    return out


def resolve(ctx, path) -> Path:
    """A path the model gave, on the remote machine (as its place in the mount)."""
    link = active(ctx)
    s = str(path or ".")
    if s == "~" or s.startswith("~/"):
        s = link.home.rstrip("/") + s[1:]
    p = Path(s)
    if not p.is_absolute():
        return Path(ctx.cwd) / p
    m, h = str(link.mount), str(ctx.home)
    if s == m or s.startswith(m + "/") or s == h or s.startswith(h + "/"):
        return p                       # already the mount, or Trismegistus's own files (saved outputs)
    return link.to_local(s)


def header_cwd(ctx) -> Optional[str]:
    link = active(ctx)
    return f"⇄ {link.host}:{link.to_remote(ctx.cwd)}" if link is not None else None


def rg(ctx) -> Optional[str]:
    link = active(ctx)
    return link.rg if link is not None else None


def kill_for(args) -> None:
    """Called when a local ssh process is killed: stop what it started on the remote machine too."""
    if not isinstance(args, (list, tuple)) or not args or args[0] != "ssh":
        return
    m = TOKEN.search(str(args[-1]))
    control = next((a.split("=", 1)[1] for a in args if isinstance(a, str) and a.startswith("ControlPath=")), None)
    link = _LINKS.get(control or "")
    if m and link is not None:
        link.kill(m.group(1))


# ── connect / disconnect ────────────────────────────────────────────────
def _target(target: str) -> tuple[str, str]:
    t = target.strip()
    if not t or " " in t or t.startswith("-"):
        raise RemoteError("Give the machine as user@host, host, or user@host:/path (an ~/.ssh/config name works).")
    host, _, path = t.partition(":")
    return host, path or "~"


class LoginRefused(RemoteError):
    """The machine turned the login down (or you cancelled it): trying again by itself cannot help."""


def _login(ctx, host: str, opts: list[str]) -> tuple[subprocess.CompletedProcess, str]:
    """One ssh login attempt. Returns ssh's result and what happened in the password box: "" (never
    asked), "given" or "cancelled"."""
    from .tools import askpass
    env = dict(os.environ)
    helper = askpass.helper_path(ctx)
    bridge = ctx.state.get("askpass")
    secrets_ = ctx.state.setdefault("ssh_secrets", {})     # passwords you chose to remember, in memory only
    saved = None
    if helper and bridge is not None:
        saved, bridge.remembered = bridge.remembered, secrets_.get(host)   # never the sudo password
        bridge.last = ""
        env.update({"SSH_ASKPASS": helper, "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": env.get("DISPLAY") or ":0"})
    else:
        opts = [*opts, "-o", "BatchMode=yes"]
    cancel = ctx.state.get("cancel")
    try:
        # stderr to a file: the ssh that stays in the background would keep a pipe open
        with tempfile.TemporaryFile("w+", errors="replace") as err:
            p = subprocess.Popen(["ssh", *opts, "-fN", host], stdout=subprocess.DEVNULL, stderr=err, env=env,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            end = time.monotonic() + 180
            while p.poll() is None:
                if time.monotonic() > end or (cancel is not None and cancel.is_set()):
                    p.kill()
                    p.wait()
                    if cancel is not None and cancel.is_set():
                        raise RemoteError("Interrupted by the user.")
                    raise RemoteError(f"No answer from {host} within 3 minutes.")
                time.sleep(0.05)
            err.seek(0)
            r = subprocess.CompletedProcess(p.args, p.returncode, "", err.read())
        asked = bridge.last if bridge is not None and helper else ""
        if r.returncode == 0 and helper and bridge.remembered is not None:
            secrets_[host] = bridge.remembered
        elif r.returncode != 0:
            secrets_.pop(host, None)
        return r, asked
    finally:
        if helper and bridge is not None:
            bridge.remembered = saved


def _login_with_keys(host: str, opts: list[str]) -> subprocess.CompletedProcess:
    """A login that never asks anything (keys, agent)."""
    # stderr to a file: the ssh that stays in the background would keep a pipe open
    with tempfile.TemporaryFile("w+", errors="replace") as err:
        try:
            code = subprocess.run(["ssh", *opts, "-o", "BatchMode=yes", "-fN", host], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=err, start_new_session=True, timeout=60).returncode
        except subprocess.TimeoutExpired:
            raise RemoteError(f"No answer from {host} within a minute.") from None
        err.seek(0)
        return subprocess.CompletedProcess(["ssh", host], code, "", err.read())


def open_master(ctx, link: "Link") -> None:
    """Log in and leave the connection open (nothing to do when it already is). A rejected password is
    asked for once more, then no further: many systems lock the account after three wrong ones."""
    if link.alive():
        return
    try:
        link.control.unlink()              # what a dead connection left behind
    except OSError:
        pass
    host = link.host
    opts = ["-o", "ControlMaster=yes", "-o", f"ControlPath={link.control}", "-o", "ControlPersist=yes",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", "-o", "ConnectTimeout=20",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "NumberOfPasswordPrompts=1", "-o", "LogLevel=ERROR"]
    # Keys first, without any question. The refusal names what the machine accepts.
    r = _login_with_keys(host, opts)
    if r.returncode == 0 and link.alive():
        return
    lines = (r.stderr or "").strip().splitlines()
    reason = lines[-1] if lines else f"ssh exit code {r.returncode}"
    if "permission denied" not in reason.lower() and "too many authentication" not in reason.lower():
        raise RemoteError(f"Could not connect to {host}: {reason}")
    if "password" in reason and "keyboard-interactive" in reason:
        # Both check the same password: ssh would send a wrong one twice per attempt and lock the account.
        opts += ["-o", "PreferredAuthentications=gssapi-with-mic,hostbased,publickey,password"]
    for attempt in (1, 2):
        ctx.state["current_command"] = f"ssh {host}" + ("" if attempt == 1 else
                                                        "   (that password was rejected: last try)")
        r, asked = _login(ctx, host, opts)
        if r.returncode == 0 and link.alive():
            return
        lines = (r.stderr or "").strip().splitlines()
        reason = lines[-1] if lines else f"ssh exit code {r.returncode}"
        if "permission denied" not in reason.lower() and "too many authentication" not in reason.lower():
            raise RemoteError(f"Could not connect to {host}: {reason}")
        if asked == "cancelled":
            raise LoginRefused(f"The password box for {host} was cancelled: not connected.")
        if not asked:
            raise LoginRefused(f"{host} refused the login ({reason}). No password was asked for: it accepts keys "
                               "only, or Trismegistus has no screen to ask on.")
    raise LoginRefused(f"{host} rejected the password twice, so Trismegistus stopped. If the password is right, "
                       "the account is probably locked after too many wrong tries: many systems refuse even the "
                       "right password for about 10 minutes (`faillock --user NAME` on that machine shows it).")


def _socket(ctx, host: str, kind: str = "") -> Path:
    sshdir = ctx.home / "ssh"
    sshdir.mkdir(parents=True, exist_ok=True)
    os.chmod(sshdir, 0o700)
    key = hashlib.sha1(f"{kind}{host}|{ctx.session_id}".encode()).hexdigest()[:10]
    return sshdir / f"cm-{key}"


# ── the ssh tool: connections beside the local workspace ────────────────
def links(ctx) -> dict[str, Link]:
    return ctx.state.setdefault("ssh_links", {})


def open_link(ctx, host: str) -> tuple[Link, bool]:
    """The open connection to *host*, opened (or reopened) when needed. True when it was just opened."""
    with _lock:
        link = links(ctx).get(host)
        if link is not None and link.alive():
            return link, False
        if link is None:
            link = Link(host, host, "~", _socket(ctx, host, "tool:"), Path("/nonexistent"))
        open_master(ctx, link)
        try:
            r = link.run('printf "home=%s\\n" "$HOME"; printf "uname=%s\\n" "$(uname -srm)"\n'
                         '( . /etc/os-release 2>/dev/null && printf "os=%s\\n" "$PRETTY_NAME" )\n'
                         'command -v bash >/dev/null && command -v base64 >/dev/null && echo bash=yes\n')
        except subprocess.TimeoutExpired:
            r = None
        info = dict(line.split("=", 1) for line in (r.stdout if r else "").splitlines() if "=" in line)
        if "bash" not in info:
            _close_master(link)
            raise RemoteError(f"{host} needs bash and base64 (coreutils) for Trismegistus to run commands there.")
        link.home, link.info = info.get("home", "/"), info
        link.cwd = link.cwd or link.home
        links(ctx)[host] = link
        _LINKS[str(link.control)] = link
        return link, True


def close_link(ctx, host: str) -> bool:
    link = links(ctx).pop(host, None)
    if link is None:
        return False
    from .tools.terminal import procs
    for p in list(procs(ctx).values()):
        if p.popen.poll() is None and str(link.control) in " ".join(map(str, p.popen.args)):
            p.kill()
    if link.alive():
        try:
            link.run(f'rm -rf "$HOME/.cache/trismegistus/{ctx.session_id}-ssh"', timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
        _close_master(link)
    _LINKS.pop(str(link.control), None)
    return True


def close_links(ctx) -> None:
    for host in list(links(ctx)):
        close_link(ctx, host)


def missing_tools() -> Optional[str]:
    if os.name == "nt":
        return "Working over SSH needs sshfs, which Trismegistus supports on Linux and macOS only."
    if not shutil.which("ssh"):
        return "ssh is not installed here."
    if not shutil.which("sshfs"):
        how = ("sudo pacman -S sshfs" if shutil.which("pacman") else "sudo apt install sshfs" if shutil.which("apt")
               else "sudo dnf install fuse-sshfs" if shutil.which("dnf") else "brew install sshfs (macFUSE)"
               if shutil.which("brew") else "install sshfs with your package manager")
        return f"sshfs is not installed here (it mounts the remote files). Install it once: {how}"
    return None


def _unmount(mount: Path) -> None:
    if not os.path.ismount(mount):
        return
    for cmd in (["fusermount3", "-u", str(mount)], ["fusermount", "-u", str(mount)], ["umount", str(mount)],
                ["fusermount3", "-uz", str(mount)], ["fusermount", "-uz", str(mount)]):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
            if not os.path.ismount(mount):
                return


def _close_master(link: Link) -> None:
    subprocess.run(["ssh", "-o", f"ControlPath={link.control}", "-O", "exit", link.host],
                   capture_output=True, stdin=subprocess.DEVNULL)


_RG_WRAPPER = '''#!{python}
# search_files' ripgrep, run on the remote machine (paths in and out translated: mount <-> remote)
import shlex, subprocess, sys
M = {mount!r}
def to_remote(a):
    return "/" if a == M else a[len(M):] if a.startswith(M + "/") else a
args = [to_remote(a) for a in sys.argv[1:]]
cmd = "exec rg " + " ".join(shlex.quote(a) for a in args)
r = subprocess.run({argv!r} + [cmd], capture_output=True)
out = r.stdout.decode(errors="replace").splitlines()
sys.stdout.write("".join((M + line if line.startswith("/") else line) + "\\n" for line in out))
sys.stderr.write(r.stderr.decode(errors="replace"))
sys.exit(r.returncode)
'''


def connect(ctx, target: str) -> Link:
    with _lock:
        if active(ctx) is not None:
            raise RemoteError(f"Already connected to {active(ctx).target}: /ssh off first.")
        if (problem := missing_tools()):
            raise RemoteError(problem)
        host, path = _target(target)
        control = _socket(ctx, host)
        sshdir, key = control.parent, control.name[3:]
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", host)[:40] or "remote"
        mount = ctx.home / "mnt" / slug
        mount.mkdir(parents=True, exist_ok=True)
        link = Link(target, host, path, control, mount)

        # 1. one SSH connection, kept open; a password or passphrase goes to the masked password box
        open_master(ctx, link)

        # 2. what the machine is, and the starting folder
        want = ('"$HOME"' + shlex.quote(path[1:]) if path.startswith("~/") else
                '"$HOME"' if path == "~" else shlex.quote(path))
        probe = ('printf "home=%s\\n" "$HOME"\n'
                 'printf "uname=%s\\n" "$(uname -srm)"\n'
                 '( . /etc/os-release 2>/dev/null && printf "os=%s\\n" "$PRETTY_NAME" )\n'
                 'command -v bash >/dev/null && echo bash=yes\n'
                 'command -v base64 >/dev/null && echo base64=yes\n'
                 'command -v rg >/dev/null && echo rg=yes\n'
                 f'cd {want} 2>/dev/null && printf "cwd=%s\\n" "$(pwd)"\n')
        try:
            r = link.run(probe, timeout=30)
        except subprocess.TimeoutExpired:
            r = None
        info = dict(line.split("=", 1) for line in (r.stdout if r else "").splitlines() if "=" in line)
        if "bash" not in info or "base64" not in info:
            _close_master(link)
            raise RemoteError(f"{host} needs bash and base64 (coreutils) for Trismegistus to run commands there.")
        if "cwd" not in info:
            _close_master(link)
            raise RemoteError(f"No folder {path} on {host}.")
        link.home, link.info = info.get("home", "/"), info

        # 3. its files, mounted here through the same connection
        _unmount(mount)
        r = subprocess.run(["sshfs", f"{host}:/", str(mount),
                            "-o", f"ssh_command=ssh -o ControlPath={control} -o ControlMaster=no -o LogLevel=ERROR",
                            "-o", "reconnect", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
                            "-o", "follow_symlinks", "-o", "idmap=user"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        if r.returncode != 0 or not os.path.ismount(mount):
            _close_master(link)
            raise RemoteError("sshfs could not mount the remote files: " + (r.stderr or r.stdout or "").strip()[-300:])

        # 4. ripgrep on the remote for search_files (instead of reading every file through the mount)
        if info.get("rg") == "yes":
            import sys
            wrapper = sshdir / f"rg-{key}"
            wrapper.write_text(_RG_WRAPPER.format(python=sys.executable, argv=link.ssh(), mount=str(mount)),
                               encoding="utf-8")
            os.chmod(wrapper, 0o700)
            link.rg = str(wrapper)

        link.saved_cwd, link.saved_start = ctx.cwd, ctx.state.get("start_cwd") or ctx.cwd
        ctx.cwd = ctx.state["start_cwd"] = str(link.to_local(info["cwd"]))
        ctx.state["remote"] = link
        ctx.state["remote_rebuild"] = True
        _LINKS[str(control)] = link
        return link


def disconnect(ctx) -> str:
    with _lock:
        link = active(ctx)
        if link is None:
            return "Not connected to a remote machine."
        from .tools.terminal import procs
        for p in list(procs(ctx).values()):          # background processes started there
            if p.popen.poll() is None and str(link.control) in " ".join(map(str, p.popen.args)):
                p.kill()
        _unmount(link.mount)
        _close_master(link)
        if link.rg:
            try:
                Path(link.rg).unlink()
            except OSError:
                pass
        ctx.state.pop("remote", None)
        _LINKS.pop(str(link.control), None)
        ctx.cwd = link.saved_cwd or ctx.cwd
        ctx.state["start_cwd"] = link.saved_start or ctx.cwd
        ctx.state["remote_rebuild"] = True
        return f"Disconnected from {link.target}. Back in {ctx.cwd}."
