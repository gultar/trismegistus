"""Electron bridge: stdio JSON-RPC server implementing the UI protocol.

The Agent talks to this via three async methods: event(), approve(), clarify().
Electron sends requests over stdin (one JSON object per line) and receives
responses/events over stdout (same format).

Protocol (JSON-RPC 2.0 style):
    Electron → Python:  {"id": N, "method": "approve", "params": {…}}
                         {"id": N, "method": "clarify", "params": {…}}
                         {"id": N, "method": "send_message", "params": {"text": "…"}}
    Python → Electron:  {"id": N, "result": {…}}
                         {"jsonrpc": "2.0", "method": "event", "params": {…}}
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

# Support both standalone invocation (python electron_bridge.py) and package import
if __name__ == "__main__":
    _hermes_root = Path(__file__).resolve().parent.parent
    if str(_hermes_root) not in sys.path:
        sys.path.insert(0, str(_hermes_root))
    from agent import Agent
    from config import Config
else:
    from .agent import Agent
    from .config import Config


class ElectronUI:
    """Implements the Agent's UI protocol via stdio JSON-RPC."""

    def __init__(self, cfg: Config, cwd: str):
        self.cfg = cfg
        self.cwd = cwd
        self.agent = Agent(cfg, self, cwd=cwd)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_approvals: dict[int, asyncio.Future] = {}
        self._pending_clarifies: dict[int, asyncio.Future] = {}
        self._msg_counter = 0
        self._send_task: asyncio.Task | None = None
        self._stdin_task: asyncio.Task | None = None

    # ── UI Protocol methods ────────────────────────────────────────────

    def event(self, kind: str, **data: Any) -> None:
        """Emit an event to the renderer (called from event loop or thread)."""
        msg = {"jsonrpc": "2.0", "method": "event", "params": {"kind": kind, **data}}
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._write, msg)
        else:
            self._write(msg)

    async def approve(self, command: str, reason: str) -> str:
        """Ask Electron to approve a command; blocks until user responds."""
        request_id = self._next_id()
        fut = asyncio.get_event_loop().create_future()
        self._pending_approvals[request_id] = fut
        msg = {"id": request_id, "method": "approve",
               "params": {"command": command, "reason": reason}}
        self._write(msg)
        try:
            verdict = await asyncio.wait_for(fut, timeout=300)  # 5 min timeout
            return str(verdict)
        except asyncio.TimeoutError:
            self._pending_approvals.pop(request_id, None)
            return "deny"

    async def clarify(self, questions: list) -> list:
        """Ask Electron to show clarification questions; blocks until answered."""
        request_id = self._next_id()
        fut = asyncio.get_event_loop().create_future()
        self._pending_clarifies[request_id] = fut
        msg = {"id": request_id, "method": "clarify", "params": {"questions": questions}}
        self._write(msg)
        try:
            answers = await asyncio.wait_for(fut, timeout=300)
            return answers if isinstance(answers, list) else []
        except asyncio.TimeoutError:
            self._pending_clarifies.pop(request_id, None)
            return []

    async def ask_secret(self, prompt: str, command: str) -> tuple:
        """Ask for a masked secret (e.g. sudo password)."""
        request_id = self._next_id()
        fut = asyncio.get_event_loop().create_future()
        self._pending_approvals[request_id] = fut
        msg = {"id": request_id, "method": "ask_secret",
               "params": {"prompt": prompt, "command": command}}
        self._write(msg)
        try:
            result = await asyncio.wait_for(fut, timeout=300)
            return tuple(result) if isinstance(result, (list, tuple)) else (None, False)
        except asyncio.TimeoutError:
            self._pending_approvals.pop(request_id, None)
            return (None, False)

    # ── internal ───────────────────────────────────────────────────────

    def _next_id(self) -> int:
        self._msg_counter += 1
        return self._msg_counter

    def _write(self, msg: dict) -> None:
        """Write a JSON-RPC message to stdout."""
        try:
            line = json.dumps(msg, ensure_ascii=False) + "\n"
            sys.stdout.write(line)
            sys.stdout.flush()
        except Exception:
            pass

    async def _read_stdin(self) -> None:
        """Read JSON-RPC requests from stdin, one per line."""
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        await asyncio.get_event_loop().connect_read_pipe(lambda: protocol, sys.stdin)

        while True:
            try:
                line = await reader.readline()
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                msg = json.loads(text)
                await self._handle_request(msg)
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    async def _handle_request(self, msg: dict) -> None:
        """Dispatch a JSON-RPC request to the appropriate handler."""
        request_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params", {})

        if method == "send_message":
            text = params.get("text", "")
            if text and not self.agent.busy:
                asyncio.ensure_future(self._run_message(text))
            elif not text:
                # Empty message: just let the agent know we're ready
                pass
            self._respond(request_id, None)

        elif method == "approve":
            # Electron is responding to a previous approval request
            verdict = params.get("verdict", "deny")
            if request_id and request_id in self._pending_approvals:
                fut = self._pending_approvals.pop(request_id)
                if not fut.done():
                    fut.set_result(verdict)

        elif method == "clarify":
            answers = params.get("answers", [])
            if request_id and request_id in self._pending_clarifies:
                fut = self._pending_clarifies.pop(request_id)
                if not fut.done():
                    fut.set_result(answers)

        elif method == "ask_secret":
            value = params.get("value")
            remember = params.get("remember", False)
            if request_id and request_id in self._pending_approvals:
                fut = self._pending_approvals.pop(request_id)
                if not fut.done():
                    fut.set_result((value, bool(remember)))

    def _respond(self, request_id: int | None, result: Any) -> None:
        """Send a response back to Electron."""
        if request_id is None:
            return
        msg = {"id": request_id, "result": result}
        self._write(msg)

    async def _run_message(self, text: str) -> None:
        """Run the agent with a user message."""
        try:
            await self.agent.run(text)
        except Exception as exc:
            self.event("error", message=str(exc))

    async def _ready(self) -> None:
        """Signal readiness to Electron."""
        msg = {"id": 0, "result": {"status": "ready", "session_id": self.agent.session_id}}
        self._write(msg)

    async def run(self) -> None:
        """Start the Electron bridge: read stdin, process agent loop."""
        self._loop = asyncio.get_running_loop()
        await self._ready()
        await self._read_stdin()

    async def shutdown(self) -> None:
        """Clean shutdown."""
        try:
            await self.agent.shutdown()
        except Exception:
            pass


def run_electron_mode(cfg: Config, args: Any) -> int:
    """Entry point for Electron mode."""
    cwd = os.path.abspath(os.path.expanduser(getattr(args, 'cwd', None) or os.getcwd()))
    ui = ElectronUI(cfg, cwd)

    # Handle --no-server and other flags
    if getattr(args, 'no_server', False):
        cfg["server"]["autostart"] = False

    async def _main():
        await ui.run()

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
    finally:
        asyncio.get_event_loop().run_until_complete(ui.shutdown())

    return 0
