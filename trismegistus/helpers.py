"""Helpers: other models (any OpenAI-compatible endpoint, e.g. PS5LM on a PS5) that the main model can hand a
self-contained task to with the `delegate` tool.

The endpoint only writes text and tool calls. The tools themselves run here, on this computer, through the
same code and approvals as the main model's: a helper gets only the tools listed for it in config.yaml
(read-only ones by default), never delegate itself, the memory, the notes or the todo list, and never sees
a sudo password (the masked box sends it to sudo only). What it answers goes back to the main model as a
tool result, to be checked like any other.
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from .config import Config

DEFAULT_TOOLS = ("read_file", "search_files", "web_search", "web_extract")
# tools that act on the main session (its memory, notes, plan, questions to you) or would recurse
NEVER = frozenset({"delegate", "clarify", "memory", "skill_manage", "todo_list", "notes"})
RESULT_CHARS = 8000        # each tool result the helper reads
ANSWER_CHARS = 60000       # the answer handed back whole up to this; beyond it, the start and the file it is saved in
FILES_CHARS = 30000        # files attached to the task, all together
CHARS_PER_TOKEN = 3.5
RETRY_DELAYS = (5, 10, 20, 30)   # seconds between tries when the endpoint does not answer (then 30 s each time)
NUDGES = 3                 # replies that only thought before the thinking itself is handed back


def configured(cfg: Config) -> list[dict]:
    """The helpers in config.yaml, normalised; entries without a name or base_url are skipped."""
    out = []
    for raw in cfg.get("helpers") or []:
        if not isinstance(raw, dict) or not raw.get("name") or not raw.get("base_url"):
            continue
        h = dict(raw)
        h["name"] = str(h["name"]).strip()
        url = str(h["base_url"]).strip().rstrip("/")
        h["base_url"] = url if url.endswith("/v1") else url + "/v1"
        tools = h.get("tools", list(DEFAULT_TOOLS))
        if tools in (None, "none", False):
            tools = []
        h["tools"] = [str(t).strip() for t in tools if str(t).strip() not in NEVER]
        h["description"] = str(h.get("description") or "").strip()
        out.append(h)
    return out


def find(cfg: Config, name: str | None) -> Optional[dict]:
    helpers = configured(cfg)
    if not helpers:
        return None
    if not name:
        return helpers[0]
    return next((h for h in helpers if h["name"].lower() == str(name).strip().lower()), None)


def prompt_list(cfg: Config) -> str:
    """One line per helper, for the system prompt."""
    lines = []
    for h in configured(cfg):
        tools = ", ".join(h["tools"]) or "no tools"
        lines.append(f"- {h['name']}: {h['description'] or 'no description'} (tools: {tools})")
    return "\n".join(lines)


def _sub_config(cfg: Config, h: dict) -> Config:
    from .tools import REGISTRY
    sub = Config(copy.deepcopy(dict(cfg)))
    m = sub.setdefault("model", {})
    m.update({"base_url": h["base_url"], "name": str(h.get("model") or h["name"]),
              "thinking": bool(h.get("thinking", True)),
              # no cap of our own on a reply (set from the helper's context once it is known), and no time limit
              "max_tokens": int(h.get("max_tokens") or 0) or 131072,
              "read_timeout": float(h.get("timeout") or 0), "tool_parsing": str(h.get("tool_parsing", "auto")),
              "api_key": h.get("api_key") or ""})
    for key in ("temperature", "top_p", "top_k", "min_p", "presence_penalty"):
        if key in h:
            m[key] = h[key]
    guard = sub.setdefault("loop_guard", {})
    guard["enabled"] = bool(h.get("loop_guard", guard.get("enabled", True)))
    if "temperature" in h:
        guard["temperature"] = h["temperature"]
    sub.setdefault("agent", {})["disabled_tools"] = sorted(set(REGISTRY) - set(h["tools"]))
    sub["helpers"] = []
    return sub


def _system_prompt(h: dict, cwd: str) -> str:
    from .prompts import date_line
    tools = ("Use your tools when the task needs facts you do not have; each tool runs on the user's "
             "computer.") if h["tools"] else "You have no tools: work only from what the task gives you."
    return (f"You are {h['name']}, a helper. Another AI agent, working for the user, gives you one self-contained "
            f"task. {tools} Do the task, then reply with the result only: complete, concise, plain text, no "
            "preamble. If something needed is missing or you could not finish, say exactly what. Never invent "
            f"file contents, command output or facts.\nWorking folder: {cwd}\n{date_line()}")


def _attach(paths: list, ctx) -> tuple[str, list[str]]:
    parts, problems, left = [], [], FILES_CHARS
    for p in paths or []:
        path = ctx.resolve(str(p))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            problems.append(f"{p}: {exc.strerror or exc}")
            continue
        if left <= 0:
            problems.append(f"{p}: not attached (the attached files' limit of {FILES_CHARS} characters is used up)")
            continue
        cut = text[:left]
        note = f"\n[... cut: only the first {len(cut)} of {len(text)} characters]" if len(cut) < len(text) else ""
        parts.append(f"=== {path} ===\n{cut}{note}")
        left -= len(cut)
    return "\n\n".join(parts), problems


async def _props(llm) -> tuple[int, str]:
    """(context size, served model) from a llama.cpp server's /props; (0, "") elsewhere."""
    root = llm.base[:-3] if llm.base.endswith("/v1") else llm.base
    try:
        r = await llm.client.get(f"{root}/props", timeout=10)
        p = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return 0, ""
    if not isinstance(p, dict):
        return 0, ""
    n_ctx = int((p.get("default_generation_settings") or {}).get("n_ctx") or p.get("n_ctx") or 0)
    return n_ctx, Path(str(p.get("model_path") or p.get("model_alias") or "")).name


def _estimate(messages: list, tools: list) -> int:
    return int((len(json.dumps(messages, ensure_ascii=False)) + len(json.dumps(tools))) / CHARS_PER_TOKEN)


def run(ctx, h: dict, task: str, files: list | None = None, progress: Optional[Callable[[str], None]] = None,
        cancel_flag: Optional[threading.Event] = None) -> dict:
    """Run helper *h* on *task* to the end, in the calling thread. Returns the delegate tool's result."""
    progress = progress or ctx.progress
    cancel_flag = cancel_flag or ctx.state.get("cancel") or threading.Event()
    t0 = time.monotonic()
    timeout = float(h.get("timeout") or 0)   # none unless you set one: a helper on a slow box takes its time
    job = _run(ctx, h, task, files or [], progress, t0, cancel_flag)
    if timeout <= 0:
        return asyncio.run(job)
    try:
        return asyncio.run(asyncio.wait_for(job, timeout))
    except asyncio.TimeoutError:
        return {"success": False, "helper": h["name"],
                "error": f"The helper {h['name']} did not finish within {timeout:.0f} s (helpers[].timeout)."}


# ── background jobs: the main model goes on; the answer comes back as a message ────────────────────
MAX_JOBS = 4


def jobs(ctx) -> dict:
    return ctx.state.setdefault("helper_jobs", {})


def start_background(ctx, h: dict, task: str, files: list | None = None) -> dict:
    """Start helper *h* on *task* in its own thread and return at once. Its card streams in the chat
    (helper_* UI events); when it ends, its answer reaches the main model as a notification, which
    starts a new turn if the main model is idle."""
    running = {j: v for j, v in jobs(ctx).items() if v["thread"].is_alive()}
    ctx.state["helper_jobs"] = running
    if len(running) >= MAX_JOBS:
        return {"success": False, "error": f"{len(running)} helper tasks are already running (at most {MAX_JOBS}). "
                "Wait for their answers, which arrive as messages."}
    ctx.state["helper_seq"] = ctx.state.get("helper_seq", 0) + 1
    job = f"h{ctx.state['helper_seq']}"
    emit = ctx.state.get("ui_event") or (lambda kind, **data: None)
    cancel = threading.Event()
    label = f"{h['name']} · job {job} · {' '.join(task.split())[:70]}"
    t0 = time.monotonic()

    def work() -> None:
        emit("helper_start", id=job, label=label)
        try:
            result = run(ctx, h, task, files, progress=lambda text: emit("helper_progress", id=job, text=text),
                         cancel_flag=cancel)
        except Exception as exc:  # never lose the job silently
            result = {"success": False, "helper": h["name"], "error": f"{type(exc).__name__}: {exc}"}
        result["job"] = job
        ok = bool(result.get("success"))
        emit("helper_end", id=job, result=json.dumps(result, ensure_ascii=False), ok=ok,
             duration=time.monotonic() - t0)
        if cancel.is_set() and not ok:
            return  # you stopped it: nothing to report to the main model
        ctx.notify(notification(job, h["name"], task, result))

    thread = threading.Thread(target=work, name=f"helper-{job}", daemon=True)
    jobs(ctx)[job] = {"thread": thread, "cancel": cancel, "helper": h["name"], "task": task, "started": time.time()}
    thread.start()
    return {"success": True, "job": job, "helper": h["name"], "status": "running in the background",
            "note": "Its answer will arrive as a new message when it is done. Carry on with other work meanwhile; "
                    "do not wait, poll or do this same task yourself. If nothing else is left to do, end your "
                    "reply now: you will be prompted again with the answer."}


def notification(job: str, name: str, task: str, result: dict) -> str:
    head = f"[Helper {name} · job {job} · {' '.join(task.split())[:80]}]"
    if result.get("success"):
        return (f"{head} finished:\n{result.get('answer', '')}\n\n(Written by another, smaller model: check it "
                "before relying on it.)")
    return f"{head} failed: {result.get('error', 'no answer')}"


def stop_all(ctx) -> int:
    n = 0
    for v in jobs(ctx).values():
        if v["thread"].is_alive():
            v["cancel"].set()
            n += 1
    return n


async def _run(ctx, h: dict, task: str, files: list, progress, t0: float, cancel_flag: threading.Event) -> dict:
    from .llm import LLM, LLMError
    from .tools import REGISTRY, askpass
    from .tools.base import ToolContext, schema_without
    from .tools.terminal import kill_all

    sub_cfg = _sub_config(ctx.cfg, h)
    sub = ToolContext(cfg=sub_cfg, home=ctx.home, cwd=ctx.cwd,
                      session_id=f"{ctx.session_id}-helper-{threading.get_ident()}",
                      approve=ctx.approve, clarify=lambda questions: [], ask_secret=ctx.ask_secret,
                      progress=lambda text: None, notify=lambda text: None,
                      state={"cancel": cancel_flag, "start_cwd": ctx.cwd})
    off = set(REGISTRY) - set(h["tools"])
    tools = [schema_without(REGISTRY[n], off) for n in h["tools"] if n in REGISTRY]
    attached, problems = _attach(files, ctx)
    user = task.strip()
    if attached:
        user += "\n\nFiles given with the task:\n\n" + attached
    if problems:
        user += "\n\nFiles that could not be attached: " + "; ".join(problems)
    messages: list[dict] = [{"role": "system", "content": _system_prompt(h, ctx.cwd)},
                            {"role": "user", "content": user}]
    llm = LLM(sub_cfg)
    llm.stream_log = ctx.home / "logs" / "helper-stream.log"
    cancel = asyncio.Event()

    async def watch_cancel():
        while not cancel_flag.is_set():
            await asyncio.sleep(0.2)
        cancel.set()

    watcher = asyncio.create_task(watch_cancel())
    used: Counter = Counter()
    steps, max_steps = 0, int(h.get("max_steps") or 0)   # 0: no limit on tool rounds
    nudges, last_thought = 0, ""
    base = {"helper": h["name"], "endpoint": h["base_url"]}

    def done(**fields: Any) -> dict:
        return {**base, "steps": steps, "tools_used": dict(used),
                "seconds": round(time.monotonic() - t0, 1), **fields}

    try:
        n_ctx, served = await _props(llm)
        if served:
            base["model"] = served
        if n_ctx and not h.get("max_tokens"):
            sub_cfg["model"]["max_tokens"] = n_ctx   # a reply may use all the context there is
        progress(f"☍ {h['name']} at {h['base_url']}{' · ' + served if served else ''}"
                 f"{f' · {n_ctx:,} tokens of context' if n_ctx else ''}\n")
        if n_ctx and _estimate(messages, tools) > 0.85 * n_ctx:
            return done(success=False, error=f"The task is about {_estimate(messages, tools):,} tokens: too big for "
                        f"{h['name']}'s {n_ctx:,}-token context. Send a shorter task or fewer files.")
        kind = ""

        def show(k: str, text: str) -> None:
            nonlocal kind
            if k != kind:
                progress({"thinking": "\n💭 ", "answer": "\n"}[k])
                kind = k
            progress(text)

        while True:
            final = bool(max_steps and steps >= max_steps) or bool(n_ctx and _estimate(messages, tools) > 0.85 * n_ctx)
            if final:
                messages.append({"role": "user", "content": "Stop using tools now: reply with your result, from "
                                 "what you have found so far."})
            kind = ""
            turn = None
            for attempt in range(1_000_000):   # the endpoint not answering is waited out, never a failure
                streaming = asyncio.create_task(llm.stream(messages, [] if final else tools,
                                                           on_reasoning=lambda s: show("thinking", s),
                                                           on_content=lambda s: show("answer", s), cancel=cancel))
                stopping = asyncio.create_task(cancel.wait())
                await asyncio.wait({streaming, stopping}, return_when=asyncio.FIRST_COMPLETED)
                stopping.cancel()
                if not streaming.done():   # stopped while the server was still silent (reading the prompt)
                    streaming.cancel()
                    try:
                        await streaming
                    except (asyncio.CancelledError, Exception):
                        pass
                    return done(success=False, error="Stopped by the user before the helper finished.")
                try:
                    turn = streaming.result()
                    break
                except LLMError as exc:
                    if exc.context_overflow:
                        raise
                    wait = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                    progress(f"\n↻ {h['name']} did not answer ({' '.join(str(exc).split())[:160]}): "
                             f"trying again in {wait} s (/helpers stop to give up)\n")
                    try:
                        await asyncio.wait_for(cancel.wait(), wait)
                        return done(success=False, error="Stopped by the user before the helper finished.")
                    except asyncio.TimeoutError:
                        pass
            if turn.interrupted or cancel_flag.is_set():
                return done(success=False, error="Stopped by the user before the helper finished.")
            if final or not turn.tool_calls:
                answer = turn.content.strip()
                if not answer and nudges < NUDGES:
                    # it thought (or went in circles) and stopped before replying: ask for the reply itself
                    nudges += 1
                    last_thought = turn.reasoning or last_thought
                    if turn.content:
                        messages.append({"role": "assistant", "content": turn.content})
                    messages.append({"role": "user", "content": "You stopped before replying. Write your reply "
                                     "now: the result itself, complete, without thinking it through again."})
                    progress("\n↻ it stopped before replying: asking for the reply itself\n")
                    continue
                if not answer:   # still nothing after asking: hand back its thinking rather than nothing
                    answer = ("(The helper gave no reply, only this thinking:)\n" +
                              (turn.reasoning or last_thought).strip()) if (turn.reasoning or last_thought) \
                        else "(The helper gave no reply.)"
                saved = _save_answer(ctx, answer)
                out = answer if len(answer) <= ANSWER_CHARS else (
                    answer[:ANSWER_CHARS] + f"\n[... {len(answer) - ANSWER_CHARS} more characters: the whole "
                    f"answer is in {saved}]")
                cut_off = turn.finish_reason == "length"
                return done(success=True, answer=out, saved_to=str(saved),
                            note=("Its reply was cut off: the helper's context was full. " if cut_off else "") +
                                 "Written by another, smaller model: check it before relying on it.")
            messages.append({"role": "assistant", "content": turn.content,
                             "tool_calls": [c.as_message() for c in turn.tool_calls]})
            for call in turn.tool_calls:
                if cancel_flag.is_set():
                    result = json.dumps({"success": False, "error": "Not run: stopped by the user."})
                else:
                    progress(f"\n→ {call.name} {(call.arguments or '')[:120]}\n")
                    result = await asyncio.to_thread(_run_tool, call, sub, set(h["tools"]))
                    used[call.name] += 1
                if len(result) > RESULT_CHARS:
                    result = result[:RESULT_CHARS] + f"\n[... {len(result) - RESULT_CHARS} more characters cut]"
                messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": result})
            steps += 1
    except LLMError as exc:
        return done(success=False, error=f"{h['name']} ({h['base_url']}): {exc}")
    finally:
        watcher.cancel()
        await llm.aclose()
        kill_all(sub)
        askpass.close(sub)


def _save_answer(ctx, answer: str) -> Path:
    d = ctx.home / "scratch" / ctx.session_id / "helpers"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"answer-{time.strftime('%H%M%S')}-{threading.get_ident() % 10000}.md"
    path.write_text(answer, encoding="utf-8")
    return path


def _run_tool(call, sub, allowed: set) -> str:
    from .tools import REGISTRY
    if call.name not in allowed or call.name not in REGISTRY:
        return json.dumps({"success": False, "error": f"{call.name} is not one of your tools. Your tools: "
                           f"{', '.join(sorted(allowed)) or 'none'}."})
    if call.parsed is None:
        return json.dumps({"success": False, "error": f"Your arguments for {call.name} were not valid JSON "
                           f"({call.parse_error}). Send the call again with a valid JSON object."})
    try:
        if call.cut:
            from .tools.files import write_cut_file
            return write_cut_file(call.parsed, sub)
        return REGISTRY[call.name].handler(call.parsed, sub)
    except Exception as exc:  # a tool bug costs one result, never the helper run
        return json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"})
