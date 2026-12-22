"""/ssh: connect the session to a remote machine (see trismegistus/remote.py)."""

from __future__ import annotations

import asyncio

from .. import remote


def _rebuild(app) -> None:
    from ..prompts import build_system_prompt
    agent = app.agent
    agent.ctx.state.pop("remote_rebuild", None)
    agent.messages[0]["content"] = build_system_prompt(app.cfg, agent.ctx, agent.memory)
    agent.save()
    app._refresh_header()
    app._refresh_sidebar()


def connected_line(link) -> str:
    os_name = link.info.get("os") or link.info.get("uname") or "Linux"
    extra = "" if link.rg else (" search_files reads through the mount there (no ripgrep on that machine): "
                                "slower on big folders.")
    return (f"⇄ Connected to {link.target} ({os_name}). Working directory: {link.info.get('cwd', '/')}. Every "
            f"tool now works on that machine: terminal, files, search, plans, notes. /ssh off comes back.{extra}")


async def command(app, arg: str) -> None:
    agent = app.agent
    word = arg.strip()
    if word.lower() in ("", "status"):
        link = remote.active(agent.ctx)
        if link is None:
            app._line("Not connected. /ssh user@host[:path] works on a remote machine (your SSH keys and "
                      "~/.ssh/config apply; a password is asked in the masked box).", "help")
        else:
            up = await asyncio.to_thread(link.alive)
            state = "up" if up else "DOWN (/ssh off, then connect again)"
            app._line(f"⇄ {link.target}: connection {state} · working directory {link.to_remote(agent.ctx.cwd)} · "
                      f"files mounted at {link.mount}", "help")
        return
    if agent.busy:
        app._line("Wait for the model to finish (or Esc), then /ssh.", "error")
        return
    if word.lower() in ("off", "disconnect", "exit", "close", "local"):
        msg = await asyncio.to_thread(remote.disconnect, agent.ctx)
        _rebuild(app)
        app._line(msg, "ok")
        return
    agent.loop = asyncio.get_running_loop()   # the password box needs it
    agent.ctx.state["cancel"].clear()         # an earlier Esc is not about this login
    app._line(f"Connecting to {word}…", "help")
    app._hint(f"Connecting to {word}… (a password, if asked, goes in the masked box)")
    try:
        link = await asyncio.to_thread(remote.connect, agent.ctx, word)
    except remote.RemoteError as exc:
        app._line(str(exc), "error")
        return
    finally:
        app._hint("Enter to send · Shift+Enter newline · select text to copy · Esc interrupts · /help")
    _rebuild(app)
    app._line(connected_line(link), "ok")
