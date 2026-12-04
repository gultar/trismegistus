"""trismegistus — a lightweight Hermes Agent for local llama.cpp models."""

from __future__ import annotations

import argparse
import os
import shlex
import sys

from .config import load_config


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="trismegistus", description="Lightweight Hermes Agent for local models.")
    p.add_argument("-C", "--cwd", default=os.getcwd(), help="working directory for the agent (default: here)")
    p.add_argument("--config", help="config file (default: ~/.trismegistus/config.yaml)")
    p.add_argument("--no-server", action="store_true", help="don't launch llama-server; use one already running")
    resume = p.add_mutually_exclusive_group()
    resume.add_argument("-r", "--resume", metavar="ID", nargs="?", const="?",
                        help="resume a saved conversation (id or unique prefix); without an id, pick it from the list")
    resume.add_argument("-c", "--continue", dest="cont", action="store_true",
                        help="continue the latest conversation in this folder")
    p.add_argument("--sessions", action="store_true", help="list saved conversations and exit")
    p.add_argument("--yolo", action="store_true", help="never ask before dangerous commands")
    p.add_argument("--no-think", action="store_true", help="send enable_thinking=false")
    p.add_argument("--no-mouse", action="store_true",
                   help="let the terminal handle the mouse: drag selects and copies like any terminal "
                        "(open panels with Tab and Enter instead of clicks)")
    p.add_argument("--no-loop-guard", action="store_true",
                   help="this run without the thinking-loop guard (same as loop_guard.enabled: false)")
    p.add_argument("--default-prompts", action="store_true",
                   help="this run with the built-in prompts, ignoring your copies in ~/.trismegistus/prompts")
    p.add_argument("--hermes-prompts", action="store_true",
                   help="this run with the original Hermes prompt wording (same as prompts.style: hermes)")
    p.add_argument("--telegram", action="store_true",
                   help="run with no TUI: talk to Trismegistus from Telegram only (pairs your account first)")
    p.add_argument("--set", action="append", metavar="SECTION.KEY=VALUE", default=[],
                   help="change one setting in config.yaml and exit (repeatable), e.g. --set server.port=8080")
    p.add_argument("--give-back", action="store_true",
                   help="start again the llama-servers Trismegistus stopped to make room (server.stop_others) and exit")
    p.add_argument("--print-server-cmd", action="store_true", help="print the llama-server command and exit")
    p.add_argument("--rollback", nargs="?", const="code", metavar="code|config|latest|list|N",
                   help="put back the previous code version (default), the previous config.yaml (config), "
                        "the newest saved code (latest, undoes a rollback), version N from the list, "
                        "or show what is saved (list)")
    p.add_argument("--restore-autostart", action="store_true",
                   help="make config.yaml start its own llama-server again (after it was set to an external "
                        "server such as InferSSD): puts back its newest saved version that did, and exits")
    p.add_argument("--snapshot", action="store_true", help=argparse.SUPPRESS)  # used by install.sh
    args = p.parse_args(argv)

    from . import rollback
    if args.snapshot:
        rollback.snapshot_code()
        return 0
    cfg = load_config(args.config)
    from pathlib import Path
    cfg_path = Path(cfg["_path"])
    if args.rollback:
        if args.rollback not in ("code", "config", "latest", "list") and not args.rollback.isdigit():
            p.error("--rollback takes code, config, latest, list or a number from --rollback list")
        if args.rollback.isdigit():
            return rollback.rollback_code(number=int(args.rollback))
        if args.rollback == "list":
            return rollback.list_versions(cfg_path)
        if args.rollback == "config":
            return rollback.rollback_config(cfg_path)
        return rollback.rollback_code(latest=args.rollback == "latest")
    if args.restore_autostart:
        return rollback.restore_autostart(cfg_path)
    rollback.snapshot_config(cfg_path)
    if args.give_back:
        from .server import LlamaServer
        started = LlamaServer(cfg).give_back()
        print("Started again: " + ", ".join(started) if started else "Nothing to start: no server is waiting "
              "(or its port is in use again).")
        return 0
    if args.set:
        from .config import set_value
        for item in args.set:
            key, sep, value = item.partition("=")
            if not sep:
                print(f"--set {item}: expected section.key=value")
                return 2
            print(set_value(cfg_path, key.strip(), value.strip()), f"({cfg_path})")
        print("Undo with: trismegistus --rollback config")
        return 0
    from . import promptfiles
    promptfiles.ENABLED = bool(cfg.get_path("prompts.overrides", True)) and not args.default_prompts
    promptfiles.set_style("hermes" if args.hermes_prompts else str(cfg.get_path("prompts.style", "compact")))
    promptfiles.snapshot_overrides()
    if args.yolo:
        cfg["agent"]["approvals"] = "off"
    if args.no_loop_guard:
        cfg.setdefault("loop_guard", {})["enabled"] = False
    if args.no_think:
        cfg["model"]["thinking"] = False
    if args.print_server_cmd:
        from .server import LlamaServer, build_command
        srv = LlamaServer(cfg)
        print(" ".join(shlex.quote(c) for c in build_command(cfg, srv.rung)))
        from .server import RAM_WARNINGS
        for w in RAM_WARNINGS:
            print("# " + w)
        if srv.rung:
            print(f"# fallback setting in use: {srv.rung_label()}  (/server reset in Trismegistus to retry your own)")
        return 0

    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if args.sessions:
        return _print_sessions(cwd)
    if args.cont:
        from .agent import latest_session
        args.resume = latest_session(cwd)
        if not args.resume:
            print(f"No saved conversation in {cwd}: starting a new one. (trismegistus -r lists them all)")
    if args.telegram and not _telegram_ready():
        return 1
    from .tui.app import HermesApp
    app = HermesApp(cfg, cwd=cwd,
                    start_server=not args.no_server and cfg.get_path("server.autostart", True),
                    resume=args.resume, telegram=args.telegram, headless=args.telegram)
    if args.telegram:
        print("Trismegistus is running with no TUI: talk to it on Telegram. Ctrl+C quits.", flush=True)
        app.run(headless=True)
    else:
        app.run(mouse=not (args.no_mouse or cfg.get_path("ui.mouse", True) is False))
    for note in getattr(app, "exit_notes", []):
        print(note)
    _print_resume_hint(app)
    return 0


def _print_sessions(cwd: str) -> int:
    import datetime as dt
    from .agent import list_sessions
    found = list_sessions()
    if not found:
        print("No saved conversations yet.")
        return 0
    home = os.path.expanduser("~")
    for s in found:
        when = dt.datetime.fromtimestamp(s["updated"]).strftime("%Y-%m-%d %H:%M")
        folder = "~" + s["cwd"][len(home):] if s["cwd"].startswith(home) else s["cwd"]
        here = "*" if s["cwd"] and os.path.realpath(s["cwd"]) == os.path.realpath(cwd) else " "
        print(f"{s['id']}  {when}  {s['turns']:>3} msgs {here} {folder:<34.34}  {s['title'][:60]}")
    print("\n* saved in this folder · trismegistus -r <id> resumes one · trismegistus -r picks from a list · "
          "trismegistus -c continues the latest here")
    return 0


def _print_resume_hint(app) -> None:
    """After quitting: how to come back to this conversation (only if it was saved)."""
    from .agent import load_session
    agent = getattr(app, "agent", None)
    if agent is None or not load_session(agent.session_id):
        return
    print(f"Conversation saved: “{agent.title or '(untitled)'}”\n"
          f"  continue it: trismegistus -r {agent.session_id}   (or trismegistus -c from the same folder)\n"
          f"  pick another: trismegistus -r")


def _telegram_ready() -> bool:
    """--telegram: make sure there is a bot token and a paired account, asking in this terminal."""
    import asyncio
    import getpass
    from . import telegram as tg
    from .config import home
    h = home()
    if not tg.token(h):
        print("Create a bot with @BotFather in Telegram (/newbot) and paste its token here (hidden).")
        value = getpass.getpass("Bot token: ").strip()
        if not tg.TOKEN_RE.match(value):
            print("That does not look like a bot token.")
            return False
        tg.save_state(h, {**tg.load_state(h), "token": value})
        print(f"Saved in {tg.state_path(h)} (readable only by you).")
    if not tg.load_state(h).get("owner_id"):
        try:
            return asyncio.run(tg.pair_in_terminal(h))
        except Exception as exc:
            print(f"Telegram: {exc}")
            return False
    return True


if __name__ == "__main__":
    sys.exit(main())
