"""remote: the model connects the session to a remote machine over SSH when the user asks for it
(after the user approves), disconnects, or checks the connection. How it works: trismegistus/remote.py."""

from __future__ import annotations

from .base import Tool, ToolContext, error, ok, register


def remote_tool(args: dict, ctx: ToolContext) -> str:
    from .. import remote
    action = str(args.get("action") or "status").lower()
    link = remote.active(ctx)
    from .ssh_tool import refused, refuse
    if action == "status":
        if link is None:
            return ok(connected=False, note="Working on the user's own computer.")
        return ok(connected=True, machine=link.target, alive=link.alive(), cwd=link.to_remote(ctx.cwd),
                  os=link.info.get("os") or link.info.get("uname", ""))
    if action == "disconnect":
        return ok(done=remote.disconnect(ctx), cwd=ctx.cwd)
    if action != "connect":
        return error("remote: action is connect, disconnect or status.")
    target = str(args.get("target") or "").strip()
    if not target:
        return error("remote connect: give target, like user@host or user@host:/path.")
    if (why := refused(ctx, target.partition(":")[0])):
        return error(why)
    if ctx.cfg.get_path("agent.approvals", "smart") != "off":
        verdict = ctx.approve(f"ssh {target}", "connects to a remote machine: every tool will then act on it")
        if verdict not in ("once", "session"):
            return error("The user did not allow connecting to that machine.")
    try:
        link = remote.connect(ctx, target)
    except remote.LoginRefused as exc:
        return error(refuse(ctx, target.partition(":")[0], str(exc)))
    except remote.RemoteError as exc:
        return error(str(exc))
    return ok(connected=link.target, os=link.info.get("os") or link.info.get("uname", ""),
              cwd=link.to_remote(ctx.cwd), home=link.home,
              note="Every tool now acts on that machine (terminal, read_file, write_file, patch, search_files). "
                   "Use its paths. remote disconnect comes back.")


register(Tool(
    name="remote", emoji="⇄",
    schema={"name": "remote", "description": (
        "Move the whole session to a remote machine: afterwards terminal, read_file, write_file, patch and "
        "search_files all act ON THAT MACHINE, with its paths, and the user's computer is out of reach until "
        "disconnect. For editing a project that lives there. To run commands there or copy files, use ssh. "
        "Only when the user asks for it; the user approves it."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["connect", "disconnect", "status"]},
            "target": {"type": "string", "description": "user@host, an ~/.ssh/config name, or user@host:/path (connect)."},
        }, "required": ["action"]}},
    handler=remote_tool,
    label=lambda a: f"{a.get('action', 'status')} {a.get('target', '')}".strip(),
))
