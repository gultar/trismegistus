"""notes: the model's own notebook for a project — short notes it writes the moment it learns
something it will need later (a decision, where something lives, a command that works, a pitfall,
what's next). Kept in <project root>/.hermes/notes.md (outside a project: ~/.trismegistus/notes/).
They are shown in the system prompt at the start of every session and after every compaction, so
they survive both; while a session runs, the tool's results show them.

Also here: the todo list of a project is kept in .hermes/todos.json, so unfinished items come back
in the next session (Trismegistus saves it whenever todo_list changes it)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .base import Tool, ToolContext, error, ok, register

MAX_NOTES = 100        # agent.notes_max
MAX_CHARS = 10**15  # no limit
PROMPT_CHARS = 10**15  # no limit


def limits(cfg) -> tuple[int, int]:
    get = (lambda k, d: cfg.get_path(k, d)) if cfg is not None else (lambda k, d: d)
    return int(get("agent.note_chars", MAX_CHARS) or MAX_CHARS), int(get("agent.notes_max", MAX_NOTES) or MAX_NOTES)
LINE = re.compile(r"^- \[(\d+)\] (.*?)(?:\s+_\((\d{4}-\d\d-\d\d)\)_)?\s*$")     # the older one-line format
MARK = re.compile(r"^<!-- note (\d+)(?: · (\d{4}-\d\d-\d\d))? -->\s*$")              # each note: a marker, then Markdown


def project_dir(cwd: str) -> Path | None:
    from ..prompts import workspace_root
    root = workspace_root(Path(cwd))
    return root / ".hermes" if root else None


def notes_file(ctx_or_cwd, home: Path | None = None) -> Path:
    """The project's notebook. With a session (ctx), the folder Trismegistus was started in decides it, so
    `cd js` in the terminal never switches to another notebook (in a plain folder, with no .git or
    project file, the notes used to follow the current folder and seemed to vanish after a compaction)."""
    if isinstance(ctx_or_cwd, str):
        cwd, start = ctx_or_cwd, None
    else:
        cwd, start = ctx_or_cwd.cwd, (ctx_or_cwd.state or {}).get("start_cwd")
    home = home if home is not None else getattr(ctx_or_cwd, "home", None)
    d = project_dir(cwd) or (project_dir(start) if start else None)
    if d is not None:
        return d / "notes.md"
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(Path(start or cwd).resolve())).strip("-")[-80:] or "root"
    return Path(home or Path.home() / ".trismegistus") / "notes" / f"{slug}.md"


def read(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    cur: dict | None = None
    for line in lines:
        if (m := MARK.match(line)):
            cur = {"id": int(m.group(1)), "text": "", "date": m.group(2) or ""}
            out.append(cur)
        elif cur is not None:
            cur["text"] += line + "\n"
        elif (m := LINE.match(line)):          # a notebook written by an older Trismegistus
            out.append({"id": int(m.group(1)), "text": m.group(2).strip(), "date": m.group(3) or ""})
    for n in out:
        n["text"] = tidy(n["text"])
    return [n for n in out if n["text"]]


def tidy(text: str) -> str:
    """Line breaks kept; trailing spaces and runs of blank lines removed."""
    lines = [l.rstrip() for l in str(text).replace("\r\n", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def write(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks = [f"<!-- note {n['id']}" + (f" · {n['date']}" if n.get("date") else "") + f" -->\n{n['text']}\n"
              for n in items]
    path.write_text("<!-- Working notes the model keeps with the notes tool; shown to it at the start of every "
                    "session. Each note starts with its <!-- note N --> line. Edit or delete freely. -->\n\n"
                    + "\n".join(blocks), encoding="utf-8")


def _one(n: dict) -> str:
    return f"[{n['id']}] {n['text']}"


def render(items: list[dict], budget: int = 0) -> str:
    """All notes, Markdown as written; with *budget*, the newest in full and older ones shortened to their
    first line so the whole fits."""
    if not budget or sum(len(n["text"]) + 8 for n in items) <= budget:
        return "\n\n".join(_one(n) for n in items)
    out, used, cut = [], 0, 0
    for n in reversed(items):                    # newest first, kept whole while there is room
        full = _one(n)
        if used + len(full) + 2 <= budget * 0.85:
            out.append(full)
            used += len(full) + 2
        else:
            first = n["text"].split("\n", 1)[0][:100].rstrip()
            out.append(f"[{n['id']}] {first}…")
            cut += 1
    out.reverse()
    return "\n\n".join(out) + (f"\n\n({cut} older notes shortened here: notes(action='list') shows them in "
                                 "full.)" if cut else "")


def _title(text: str) -> str:
    first = text.strip().split("\n", 1)[0]
    return re.sub(r"^#+\s*", "", first).strip().lower()


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()).lower() == " ".join(b.split()).lower()


def notes(args: dict, ctx: ToolContext) -> str:
    path = notes_file(ctx)
    items = read(path)
    raw = next((args[k] for k in ("text", "content", "note", "body") if isinstance(args.get(k), str)), "")
    action = str(args.get("action") or ("add" if raw else "list")).strip().lower()
    action = {"edit": "update", "replace": "update", "delete": "remove", "append": "add", "show": "list"}.get(action, action)
    text = tidy(raw)
    nid = args.get("id", args.get("note_id"))
    if nid is not None and str(nid).strip() != "":
        m = re.search(r"\d+", str(nid))
        if not m:
            return error(f"'id' must be a note number like 3, not {nid!r}.")
        nid = int(m.group())
    else:
        nid = None
    if action == "list":
        return ok(file=str(path), count=len(items), notes=render(items) or "(none yet)")
    max_chars, max_notes = limits(ctx.cfg)
    if action in ("add", "update"):
        if not text:
            return error(f"notes {action}: give the note in 'text'.")
    today = time.strftime("%Y-%m-%d")
    if action == "add":
        if len(items) >= max_notes:
            return error(f"The notebook is full ({max_notes} notes). Remove notes that no longer hold, or merge "
                         "related ones with update, then add this one.", notes=render(items))
        same = next((n for n in items if _same(n["text"], text)), None)
        if same:
            return ok(file=str(path), note=f"Already noted as [{same['id']}].", notes=render(items))
        titled = next((n for n in items if "\n" in text and _title(n["text"]) and _title(n["text"]) == _title(text)), None)
        if titled:   # the same heading again: a newer version of that note, not a second one
            titled.update(text=text, date=today)
            write(path, items)
            return ok(file=str(path), updated=titled["id"], note=f"Updated [{titled['id']}] (same heading).",
                      count=len(items), notes=render(items))
        new = {"id": max((n["id"] for n in items), default=0) + 1, "text": text, "date": today}
        items.append(new)
        write(path, items)
        return ok(file=str(path), added=new["id"], count=len(items), notes=render(items))
    target = next((n for n in items if n["id"] == nid), None)
    if target is None:
        return error(f"No note [{nid}]. Current notes:\n" + (render(items) or "(none)"))
    if action == "update":
        target.update(text=text, date=today)
    elif action == "remove":
        items.remove(target)
    else:
        return error("action must be add, update, remove or list.")
    write(path, items)
    return ok(file=str(path), count=len(items), notes=render(items) or "(none left)")


# ── the todo list of a project, across sessions ───────────────────────────
def todos_file(cwd: str) -> Path | None:
    d = project_dir(cwd)
    return d / "todos.json" if d else None


def save_todos(cwd: str, todos: list[dict]) -> None:
    path = todos_file(cwd)
    if path is None:
        return
    try:
        if todos:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(todos, ensure_ascii=False, indent=1), encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def unfinished_todos(cwd: str) -> list[dict]:
    path = todos_file(cwd)
    try:
        items = json.loads(path.read_text(encoding="utf-8")) if path else []
    except (OSError, ValueError):
        return []
    if not isinstance(items, list) or not any(isinstance(t, dict) and t.get("status") in ("pending", "in_progress")
                                              for t in items):
        return []
    return [t for t in items if isinstance(t, dict) and t.get("id")]


register(Tool(
    name="notes", emoji="🗒",
    schema={"name": "notes", "description": "(from prompts/tool_notes.md)", "parameters": {
        "type": "object", "properties": {
            "action": {"type": "string", "enum": ["add", "update", "remove", "list"],
                       "description": "add (default when text is given), update, remove, list."},
            "text": {"type": "string", "description": "The note, in Markdown if useful (a heading, a list). One "
                     "topic per note."},
            "id": {"type": "integer", "description": "The note's number, for update and remove."},
        }}},
    handler=notes, label=lambda a: (a.get("action") or "add") + (f" [{a['id']}]" if a.get("id") else "")
    + (": " + str(a.get("text"))[:70] if a.get("text") else ""),
))
