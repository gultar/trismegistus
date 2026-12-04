"""delegate: hand a self-contained task to a helper model (helpers in config.yaml; see trismegistus/helpers.py)."""

from __future__ import annotations

from .. import helpers
from .base import Tool, ToolContext, error, ok, register, short


def delegate(args: dict, ctx: ToolContext) -> str:
    task = str(args.get("task") or "").strip()
    if not task:
        return error("Give the helper a task: everything it needs to know, in one message.")
    h = helpers.find(ctx.cfg, args.get("helper"))
    if h is None:
        names = ", ".join(x["name"] for x in helpers.configured(ctx.cfg))
        return error(f"No helper named {args.get('helper')!r}. Helpers: {names or 'none configured'}.")
    files = args.get("files") or []
    if isinstance(files, str):
        files = [files]
    result = helpers.start_background(ctx, h, task, files)   # never waits: the answer comes back as a message
    return ok(**result) if result.get("success") else error(result.pop("error"), **result)


register(Tool(
    name="delegate", emoji="☍",
    schema={"name": "delegate", "description": "Hand a self-contained task to a helper model.", "parameters": {
        "type": "object", "properties": {
            "task": {"type": "string", "description": "The complete task for the helper: what to do, what to "
                     "return, and every fact it needs. It sees nothing of this conversation."},
            "helper": {"type": "string", "description": "Which helper (a name from the Helpers list). Default: "
                       "the first one."},
            "files": {"type": "array", "items": {"type": "string"},
                      "description": "Text files to attach to the task (read here, sent to the helper)."},
        }, "required": ["task"]}},
    handler=delegate,
    label=lambda a: (f"{a.get('helper') or ''} · " if a.get("helper") else "") + short(a.get("task", ""), 80),
))
