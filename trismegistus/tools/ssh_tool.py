"""ssh: run commands on another machine and copy files, over one connection that stays open, while the
workspace stays on the user's computer. The connection (trismegistus/remote.py): opened on first use, the
password typed by the user in the masked box, reopened by itself when it drops, closed on quit."""

from __future__ import annotations

import json
import posixpath
import time
from pathlib import Path

from .base import Tool, ToolContext, error, ok, register, short


def refused(ctx: ToolContext, host: str) -> str:
    """Why no new login to *host* is tried before the user's next message ("" when it may be)."""
    why = ctx.state.get("ssh_refused", {}).get(host)
    return f"Not tried again: {why}" if why else ""


def refuse(ctx: ToolContext, host: str, why: str) -> str:
    why += (" Do not retry and do not look for another way in: tell the user what happened and stop; they can "
            "answer when it can be tried again.")
    ctx.state.setdefault("ssh_refused", {})[host] = why
    return why


def _remote_path(link, path: str) -> str:
    if path == "~" or path.startswith("~/"):
        return link.home.rstrip("/") + path[1:]
    return path if path.startswith("/") else posixpath.join(link.cwd or link.home, path)


def ssh_tool(args: dict, ctx: ToolContext) -> str:
    from .. import remote
    from .terminal import FOREGROUND_MAX_TIMEOUT, BgProcess, dangerous_reason, procs, run_foreground
    host = str(args.get("host") or "").strip()
    command = str(args.get("command") or "")
    action = str(args.get("action") or ("run" if command else "status")).lower()
    open_now = remote.links(ctx)
    if action == "status":
        return ok(connections=[{"host": h, "connected": k.alive(), "cwd": k.cwd} for h, k in open_now.items()])
    if not host and len(open_now) == 1:
        host = next(iter(open_now))
    if not host or host.startswith("-") or any(c.isspace() for c in host) or ":" in host:
        return error('ssh: give host, like "user@192.168.1.10" or an ~/.ssh/config name.', connected_to=list(open_now))
    if action == "close":
        return ok(closed=remote.close_link(ctx, host), host=host)
    if action not in ("run", "upload", "download"):
        return error("ssh: action is run, upload, download, status or close.")
    if action == "run" and not command.strip():
        return error("ssh run: give the command.")
    local, there = str(args.get("local") or ""), str(args.get("remote") or "")
    if action != "run" and not (local and there):
        return error(f"ssh {action}: give local (path on the user's computer) and remote (path on {host}).")

    # approvals: each machine once per session, then risky commands like terminal's
    if ctx.cfg.get_path("agent.approvals", "smart") != "off":
        allowed = ctx.state.setdefault("ssh_allowed", set())
        if host not in allowed:
            if ctx.approve(f"ssh {host}", "opens a connection to that machine, kept open for this session") \
                    not in ("once", "session"):
                return error(refuse(ctx, host, f"The user did not allow connecting to {host}."))
            allowed.add(host)
        reason = dangerous_reason(command) if action == "run" else None
        approved = ctx.state.setdefault("approved_reasons", set())
        key = f"{host}: {reason}"
        if reason and key not in approved:
            verdict = ctx.approve(f"[{host}] {command}", reason)
            if verdict == "session":
                approved.add(key)
            elif verdict != "once":
                return error(f"The user denied this command ({reason}). Do not retry it; choose another approach or "
                             "ask the user.", exit_code=-1)

    known = open_now.get(host)
    if (why := refused(ctx, host)) and not (known is not None and known.alive()):
        return error(why)
    try:
        link, fresh = remote.open_link(ctx, host)
    except remote.LoginRefused as exc:
        return error(refuse(ctx, host, str(exc)))
    except (remote.RemoteError, OSError) as exc:
        return error(str(exc))

    timeout = int(args.get("timeout") or ctx.cfg.get_path("agent.terminal_timeout", 180))
    background = bool(args.get("background", False)) or timeout > FOREGROUND_MAX_TIMEOUT
    if action == "run":
        argv, shown = link.tool_argv(ctx, command, persist=not background), f"[{host}] {command}"
    else:
        here = Path(local).expanduser()
        here = str(here if here.is_absolute() else Path(ctx.cwd) / here)
        if action == "upload" and not Path(here).exists():
            return error(f"No file {here} on the user's computer.")
        far = f"{host}:{_remote_path(link, there)}"
        argv = ["scp", "-r", "-p", "-o", f"ControlPath={link.control}", "-o", "ControlMaster=no", "-o",
                "BatchMode=yes", "-o", "LogLevel=ERROR", *([here, far] if action == "upload" else [far, here])]
        shown = f"[{host}] {action} {local if action == 'upload' else there}"
    where = {"host": host}
    if fresh:
        where["connection"] = (f"Connected ({link.info.get('os') or link.info.get('uname', '')}). It stays open: the "
                               "next calls reuse it, no login.")
    if background:
        p = BgProcess(ctx, shown, None, args.get("notify", True), argv=argv)
        procs(ctx)[p.id] = p
        time.sleep(0.5)
        return ok(**where, session_id=p.id, status=p.status(), output_so_far=p.text()[-2000:],
                  note="Running in the background; you will be notified when it exits. process_manage polls, waits or "
                       "kills it. It ends if the connection closes: start a job that must outlive it with "
                       "`nohup ... >log 2>&1 &` instead.")
    result = json.loads(run_foreground(ctx, shown, timeout, None, argv=argv))
    result.pop("cwd", None)
    if action == "run":
        result["cwd"] = link.tool_cwd(ctx)
        out = str(result.get("output") or "")
        if "sudo:" in out and ("password is required" in out or "terminal is required" in out):
            result["hint"] = (f"sudo on {host} needs a password, which cannot be typed from here. Give the user the exact "
                              "command to run there themselves.")
    if result.get("exit_code") == 255 and not link.alive():
        result["error"] = f"The connection to {host} dropped. The next ssh call opens it again."
    return ok(**where, **result)


register(Tool(
    name="ssh", emoji="⇄",
    schema={"name": "ssh", "description": (
        "Run commands on another machine and copy files to or from it. The first call connects; the connection stays "
        "open and later calls reuse it. The working directory and exported variables persist there between calls. "
        "If a password is needed, the user types it in a masked box: never ask for it, never put one in a command, "
        "and never use sshpass, pexpect or a helper script. terminal and the file tools keep working on the user's "
        "own computer."),
        "parameters": {"type": "object", "properties": {
            "host": {"type": "string", "description": "user@host or an ~/.ssh/config name."},
            "command": {"type": "string", "description": "Shell command (bash) to run on that machine."},
            "action": {"type": "string", "enum": ["run", "upload", "download", "status", "close"],
                       "description": "Default run. upload / download copy a file or folder."},
            "local": {"type": "string", "description": "upload/download: path on the user's computer."},
            "remote": {"type": "string", "description": "upload/download: path on that machine."},
            "timeout": {"type": "integer", "minimum": 1, "description": "Max seconds (default 180)."},
            "background": {"type": "boolean", "description": "For long jobs: returns at once with a session_id."},
        }, "required": ["host"]}},
    handler=ssh_tool,
    label=lambda a: short(f"{a.get('host', '')} " + (a.get("command") or " ".join(
        str(a.get(k) or "") for k in ("action", "local", "remote"))), 90).strip(),
))
