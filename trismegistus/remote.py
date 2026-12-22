"""Work on a remote machine over SSH: while connected, the remote machine IS the workspace.

/ssh user@host[:path] (or the model's remote tool, after you approve) opens one SSH connection and
keeps it open; everything then happens on that machine:
- terminal and background processes run there, in its working directory (cd persists, like locally);
- read_file, write_file, patch, search_files, plans, project notes… use its files, through an sshfs
  mount of its filesystem at ~/.trismegistus/mnt/<host> (search_files runs ripgrep on the remote
  when it has it);
- the model only ever sees the remote machine's own paths (/home/ubuntu/app.py), never the mount.
/ssh off (or quitting) unmounts and closes the connection; you are back where you were.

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
import threading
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
        token = uuid.uuid4().hex[:12]
        start = self.to_remote(workdir or ctx.cwd)
        q = shlex.quote
        lines = [
            f'd="$HOME/.cache/trismegistus/{ctx.session_id}"',
            'mkdir -p "$d" 2>/dev/null',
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
        key = hashlib.sha1(f"{host}|{ctx.session_id}".encode()).hexdigest()[:10]
        sshdir = ctx.home / "ssh"
        sshdir.mkdir(parents=True, exist_ok=True)
        os.chmod(sshdir, 0o700)
        control = sshdir / f"cm-{key}"
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", host)[:40] or "remote"
        mount = ctx.home / "mnt" / slug
        mount.mkdir(parents=True, exist_ok=True)
        link = Link(target, host, path, control, mount)

        # 1. one SSH connection, kept open; a password or passphrase goes to the masked password box
        env = dict(os.environ)
        opts = ["-o", "ControlMaster=yes", "-o", f"ControlPath={control}", "-o", "ControlPersist=yes",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", "-o", "ConnectTimeout=20",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR"]
        from .tools import askpass
        helper = askpass.helper_path(ctx)
        bridge, saved = ctx.state.get("askpass"), None
        if helper and bridge is not None:
            saved, bridge.remembered = bridge.remembered, None    # never hand the sudo password to ssh
            env.update({"SSH_ASKPASS": helper, "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": env.get("DISPLAY") or ":0"})
        else:
            opts += ["-o", "BatchMode=yes"]
        ctx.state["current_command"] = f"ssh {host}"
        try:
            r = subprocess.run(["ssh", *opts, "-fN", host], capture_output=True, text=True, env=env,
                               stdin=subprocess.DEVNULL, timeout=180, start_new_session=True)
        except subprocess.TimeoutExpired:
            raise RemoteError(f"No answer from {host} within 3 minutes.")
        finally:
            if bridge is not None and saved is not None:
                bridge.remembered = saved
        if r.returncode != 0 or not link.alive():
            msg = (r.stderr or r.stdout or "").strip().splitlines()
            raise RemoteError(f"Could not connect to {host}: " + (msg[-1] if msg else f"ssh exit code {r.returncode}"))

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
