"""Modal screens: command approval, clarify questions, conversations, password, skills."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Optional

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, OptionList, SelectionList, Static
from textual.widgets.option_list import Option


class ApprovalScreen(ModalScreen[str]):
    BINDINGS = [Binding("y", "pick('once')", "Allow once"), Binding("a", "pick('session')", "Allow for session"),
                Binding("n,escape", "pick('deny')", "Deny")]

    def __init__(self, command: str, reason: str):
        super().__init__()
        self.command, self.reason = command, reason

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog approval"):
            yield Label(self.reason_phrase(), classes="dialog-title", markup=False)
            # A long command scrolls inside its box; the buttons below always stay on screen.
            with VerticalScroll(classes="dialog-code-scroll"):
                yield Static(self.command, classes="dialog-code", markup=False)
            yield Label("y allow once · a allow for this session · n or Esc deny · /yolo stops these questions",
                        classes="dialog-keys", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button("Allow once  y", id="once", variant="primary")
                yield Button("Allow for this session  a", id="session")
                yield Button("Deny  n", id="deny", variant="error")

    def reason_phrase(self) -> str:
        if self.reason.startswith("plan mode"):
            return "Plan mode: this command isn't on the read-only list. Run it anyway?"
        return f"Run this command? It matches a risky pattern: {self.reason}."

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id or "deny")

    def action_pick(self, verdict: str) -> None:
        self.dismiss(verdict)


class ClarifyScreen(ModalScreen[list]):
    BINDINGS = [Binding("escape", "cancel", "Dismiss")]

    def __init__(self, questions: list[dict]):
        super().__init__()
        self.questions = questions

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog clarify"):
            yield Label("Hermes needs a decision", classes="dialog-title")
            with VerticalScroll(classes="clarify-scroll"):
                for i, q in enumerate(self.questions):
                    yield Label(q["question"], classes="clarify-q", markup=False)
                    choices = q.get("choices") or []
                    if choices and q.get("multi_select"):
                        yield SelectionList[str](*[(c, c) for c in choices], id=f"q{i}")
                    elif choices:
                        opts = [Option(("★ " if j == 0 else "  ") + c, id=f"c{j}") for j, c in enumerate(choices)]
                        yield OptionList(*opts, id=f"q{i}")
                    yield Input(placeholder="Other / your answer", id=f"t{i}")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Send answers", id="send", variant="primary")
                yield Button("Let Hermes decide", id="skip")

    def _answers(self) -> list:
        out = []
        for i, q in enumerate(self.questions):
            typed = self.query_one(f"#t{i}", Input).value.strip()
            if typed:
                out.append(typed)
                continue
            choices = q.get("choices") or []
            if choices and q.get("multi_select"):
                out.append(list(self.query_one(f"#q{i}", SelectionList).selected))
            elif choices:
                ol = self.query_one(f"#q{i}", OptionList)
                out.append(choices[ol.highlighted] if ol.highlighted is not None else "")
            else:
                out.append("")
        return out

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._answers() if event.button.id == "send" else [])

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(self._answers())

    def action_cancel(self) -> None:
        self.dismiss([])


class SessionScreen(ModalScreen[str]):
    """Conversations: search, open, rename, delete. Returns the id to open, or "" for none."""
    BINDINGS = [Binding("escape", "back", "Close"),
                Binding("f2,ctrl+r", "rename", "Rename", priority=True),
                Binding("ctrl+d", "delete", "Delete", priority=True),
                Binding("ctrl+f", "scope", "This folder / all", priority=True)]
    KEYS = "Enter open · F2 or Ctrl+R rename · Ctrl+D delete · Ctrl+F this folder / all · Tab list ↔ search · Esc close"

    def __init__(self, sessions: list[dict], current: str = "", cwd: str = "", busy: bool = False,
                 rename=None, delete=None, reload=None):
        super().__init__()
        self.sessions, self.current, self.cwd, self.busy = sessions, current, cwd, busy
        self.do_rename, self.do_delete, self.reload = rename, delete, reload
        self.shown: list[dict] = []
        self.here_only = False
        self.renaming = ""          # id being renamed (the search box holds the new title meanwhile)
        self.query_text = ""
        self.pending_delete = ""

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog sessions"):
            yield Label("Conversations", id="session-title", classes="dialog-title")
            yield Input(placeholder="Search titles, messages and folders", id="session-search")
            with Horizontal(classes="sessions-body"):
                yield OptionList(id="session-list")
                with VerticalScroll(id="session-preview-scroll"):
                    yield Static("", id="session-preview", markup=False)
            yield Static("", id="session-status", classes="dialog-keys", markup=False)
            yield Static(self.KEYS, classes="dialog-keys", markup=False)

    def on_mount(self) -> None:
        self.query_one("#session-search", Input).focus()
        self.call_after_refresh(self._fill)      # after layout: rows are cut to the list's width

    def on_resize(self) -> None:
        s = self._highlighted() if self.is_mounted else None
        self.call_after_refresh(lambda: self._fill(s["id"] if s else ""))

    # ── list ──
    @staticmethod
    def _short(path: str, width: int = 34) -> str:
        home = str(Path.home())
        if path == home or path.startswith(home + "/"):
            path = "~" + path[len(home):]
        return path if len(path) <= width else "…" + path[-(width - 1):]

    def _label(self, s: dict) -> str:
        """One line that fits the list: mark, title (as wide as there is room), date, messages, folder name."""
        when = dt.datetime.fromtimestamp(s["updated"]).strftime("%b %d %H:%M")
        mark = "●" if s["id"] == self.current else " "
        folder = Path(s["cwd"]).name if s["cwd"] else "?"
        width = self.query_one("#session-list", OptionList).content_region.width or 80
        tail = f"{when}  {s['turns']:>3}" + (f"  {folder[:16]:<16}" if width >= 90 else "")
        room = max(12, width - len(tail) - 5)
        title = s["title"] if len(s["title"]) <= room else s["title"][:room - 1] + "…"
        return f"{mark} {title:<{room}} {tail}"

    def _matches(self, s: dict) -> bool:
        if self.here_only and not self._here(s):
            return False
        hay = " ".join((s["title"], s["first"], s["last"], s["cwd"], s["id"])).lower()
        return all(w in hay for w in self.query_text.lower().split())

    def _here(self, s: dict) -> bool:
        try:
            return bool(s["cwd"]) and Path(s["cwd"]).resolve() == Path(self.cwd).resolve()
        except OSError:
            return False

    def _fill(self, keep: str = "") -> None:
        self.shown = [s for s in self.sessions if self._matches(s)]
        ol = self.query_one("#session-list", OptionList)
        ol.clear_options()
        ol.add_options([Option(self._label(s), id=s["id"]) for s in self.shown])
        scope = f"in {self._short(self.cwd, 50)}" if self.here_only else "everywhere"
        self.query_one("#session-title", Label).update(
            f"Conversations · {len(self.shown)} of {len(self.sessions)} · {scope}")
        if self.shown:
            ids = [s["id"] for s in self.shown]
            ol.highlighted = ids.index(keep) if keep in ids else 0
            self._preview(self.shown[ol.highlighted])
        else:
            self.query_one("#session-preview", Static).update(
                "No saved conversation matches." if self.sessions else
                "No saved conversations yet. A conversation is saved after its first message.")
        self._status("")

    def _highlighted(self) -> Optional[dict]:
        ol = self.query_one("#session-list", OptionList)
        if ol.highlighted is None or not self.shown:
            return None
        return self.shown[ol.highlighted]

    def _preview(self, s: dict) -> None:
        when = dt.datetime.fromtimestamp(s["updated"]).strftime("%Y-%m-%d %H:%M")
        lines = [s["title"], f"{s['turns']} message{'s' if s['turns'] != 1 else ''} · last active {when}",
                 f"Folder: {self._short(s['cwd'], 300) if s['cwd'] else '?'}", f"Id: {s['id']}  (trismegistus -r {s['id']})"]
        if s["id"] == self.current:
            lines.append("● the conversation you are in")
        if s["first"]:
            lines += ["", "You asked:", s["first"]]
        if s["last"]:
            lines += ["", "Last answer:", s["last"]]
        self.query_one("#session-preview", Static).update("\n".join(lines))
        self.query_one("#session-preview-scroll", VerticalScroll).scroll_home(animate=False)

    def _status(self, text: str) -> None:
        self.query_one("#session-status", Static).update(text)

    # ── events ──
    def on_input_changed(self, event: Input.Changed) -> None:
        if not self.renaming:
            self.query_text = event.value
            self.pending_delete = ""
            self._fill()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.renaming:
            self._finish_rename(event.value)
        elif (s := self._highlighted()):
            self._open(s)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id is not None and (s := next((x for x in self.shown if x["id"] == event.option.id), None)):
            self.pending_delete = ""
            self._preview(s)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if (s := next((x for x in self.shown if x["id"] == event.option.id), None)):
            self._open(s)

    def _open(self, s: dict) -> None:
        if s["id"] == self.current:
            self.dismiss("")
        elif self.busy:
            self._status("Hermes is working: stop it first (Esc in the chat), then open another conversation.")
        else:
            self.dismiss(s["id"])

    # ── actions ──
    def action_rename(self) -> None:
        s = self._highlighted()
        if not s or self.renaming:
            return
        self.renaming = s["id"]
        box = self.query_one("#session-search", Input)
        box.value, box.placeholder = s["title"] if s["title"] != "(untitled)" else "", "New title"
        box.focus()
        box.action_end()
        self._status(f"New title for “{s['title']}”: Enter saves · Esc cancels")

    def _finish_rename(self, title: str) -> None:
        sid, self.renaming = self.renaming, ""
        message = self.do_rename(sid, title) if self.do_rename and title.strip() else "Title unchanged."
        self._restore_search()
        self._refresh(sid)
        self._status(message)

    def _restore_search(self) -> None:
        box = self.query_one("#session-search", Input)
        with box.prevent(Input.Changed):
            box.value = self.query_text
        box.placeholder = "Search titles, messages and folders"

    def _refresh(self, keep: str = "") -> None:
        if self.reload:
            self.sessions = self.reload()
        self._fill(keep)

    def action_delete(self) -> None:
        s = self._highlighted()
        if not s or self.renaming:
            return
        if s["id"] == self.current:
            self._status("This is the conversation you are in: start a new one (/new) before deleting it.")
            return
        if self.pending_delete != s["id"]:
            self.pending_delete = s["id"]
            self._status(f"Delete “{s['title']}” for good? Ctrl+D again deletes it · Esc cancels")
            return
        self.pending_delete = ""
        index = self.shown.index(s)
        message = self.do_delete(s["id"]) if self.do_delete else ""
        self._refresh()
        if self.shown:
            ol = self.query_one("#session-list", OptionList)
            ol.highlighted = min(index, len(self.shown) - 1)
        self._status(message)

    def action_scope(self) -> None:
        if not self.renaming:
            self.here_only = not self.here_only
            s = self._highlighted()
            self._fill(s["id"] if s else "")

    def action_back(self) -> None:
        if self.renaming:
            self.renaming = ""
            self._restore_search()
            self._status("Rename cancelled.")
        elif self.pending_delete:
            self.pending_delete = ""
            self._status("Not deleted.")
        else:
            self.dismiss("")


class SecretScreen(ModalScreen[tuple]):
    """Masked password box for sudo. The answer goes to sudo only, never to the model."""
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, prompt: str, command: str, placeholder: str = "", remember: Optional[str] = None,
                 send: str = ""):
        super().__init__()
        self.prompt, self.command = prompt, command
        self.placeholder = placeholder or "Your password (hidden; goes to sudo only, never to the model)"
        self.remember = "Remember until Trismegistus quits (kept in memory only)" if remember is None else remember
        self.send = send or "Send to sudo"

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog secret"):
            yield Label(self.prompt or "Password:", classes="dialog-title", markup=False)
            if self.command:
                yield Static(self.command, classes="dialog-code", markup=False)
            yield Input(password=True, placeholder=self.placeholder, id="secret")
            yield Checkbox(self.remember, id="remember", classes="" if self.remember else "hidden")
            with Horizontal(classes="dialog-buttons"):
                yield Button(self.send, id="ok", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#secret", Input).focus()

    def _answer(self) -> tuple:
        return self.query_one("#secret", Input).value, self.query_one("#remember", Checkbox).value

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(self._answer())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._answer() if event.button.id == "ok" else (None, False))

    def action_cancel(self) -> None:
        self.dismiss((None, False))


class SkillBrowser(ModalScreen[list]):
    """/skills browse: search the catalogue, read a skill, Enter adds it (or removes one you added)."""
    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, entries: list[dict], toggle):
        super().__init__()
        self.entries, self.toggle, self.changes = entries, toggle, []
        self.shown: list[dict] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog skillbrowser"):
            yield Label(f"Skills catalogue · {len(self.entries)} skills · Enter adds / removes · Esc closes",
                        classes="dialog-title")
            yield Input(placeholder="Search: name, category or words from the description", id="skill-search")
            with Horizontal(classes="skillbrowser-body"):
                yield OptionList(id="skill-list")
                with VerticalScroll(id="skill-preview-scroll"):
                    yield Static("", id="skill-preview", markup=False)
            yield Static("", id="skill-status", classes="dialog-keys", markup=False)

    def on_mount(self) -> None:
        self._fill("")
        self.query_one("#skill-search", Input).focus()

    def _label(self, e: dict) -> str:
        mark = "✓" if e["added"] else "⚠" if e["hints"] else " "
        return f"{mark} {e['name'][:34]:<34} {e['category'][:22]}"

    def _fill(self, query: str) -> None:
        from ..skillcatalog import matches
        self.shown = [e for e in self.entries if matches(e, query)]
        ol = self.query_one("#skill-list", OptionList)
        ol.clear_options()
        ol.add_options([Option(self._label(e), id=str(i)) for i, e in enumerate(self.shown)])
        if self.shown:
            ol.highlighted = 0
            self._preview(self.shown[0])
        else:
            self.query_one("#skill-preview", Static).update("No skill matches.")
        self.query_one("#skill-status", Static).update(
            f"{len(self.shown)} shown · ✓ added · ⚠ may need tools Trismegistus lacks · Tab: list ↔ search")

    def _preview(self, e: dict) -> None:
        lines = [e["name"], e["description"], f"{e['category']} · {e['dir']}"]
        if e["hints"]:
            lines.append("⚠ " + "; ".join(e["hints"]))
        lines.append("✓ added (Enter removes it)" if e["removable"] else "✓ already in your skills" if e["added"]
                     else "Enter adds it to ~/.trismegistus/skills")
        body = e["body"].strip().splitlines()
        lines += ["", *body[:80], *(["", f"… {len(body) - 80} more lines"] if len(body) > 80 else [])]
        self.query_one("#skill-preview", Static).update("\n".join(lines))
        self.query_one("#skill-preview-scroll", VerticalScroll).scroll_home(animate=False)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._fill(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.query_one("#skill-list", OptionList).focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id is not None:
            self._preview(self.shown[int(event.option.id)])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        e = self.shown[int(event.option.id)]
        message = self.toggle(e)          # adds or removes; returns what happened
        self.changes.append(message)
        self.query_one("#skill-list", OptionList).replace_option_prompt(event.option.id, self._label(e))
        self._preview(e)
        self.query_one("#skill-status", Static).update(message)

    def action_close(self) -> None:
        self.dismiss(self.changes)
