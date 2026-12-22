"""Skins: the whole look of the terminal UI in one choice (colours, header stage colours, tool symbols, the
thinking indicator). Chosen with /skin (a menu, live preview) or F8; saved as ui.skin in config.yaml.

Works by translation, so the rest of the UI needs no changes: every colour of the original "lapis" palette
(in app.tcss and in the colour constants of the UI modules) is mapped to the same role in the chosen skin.
"""
from __future__ import annotations

import inspect
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option
from textual.containers import Vertical

# ── palettes ────────────────────────────────────────────────────────────────────────────────────────────
# The original look, by role. Every skin gives the same roles their own colour.
BASE = {
    "bg": "#161b29", "surface": "#1f2638", "side": "#1b2131", "panel": "#273047", "panel2": "#222a3e",
    "deep": "#0d1018", "border": "#2b3349", "scroll": "#3a4360",
    "accent": "#c8a04a", "warn": "#e0a84f", "ok": "#6fb5a0", "ok_soft": "#a9c9bd", "err": "#d0705f",
    "dusk": "#8c90b8", "dusk_soft": "#a7aec4",
    "fg": "#e7e1d1", "strong": "#f1ecdf", "soft": "#c9c3b4", "soft2": "#b9b4a6", "dim": "#7d8399", "hint": "#5f6680",
}


def _rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _mix(a: str, b: str, t: float) -> str:
    ra, rb = _rgb(a), _rgb(b)
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ra, rb))


def _lum(h: str) -> float:
    def ch(c):
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = _rgb(h)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _readable(color: str, bg: str, ratio: float, toward: str) -> str:
    """The colour, moved toward `toward` (the main text colour) until it reads at `ratio` on bg."""
    for i in range(21):
        c = _mix(color, toward, i / 20)
        if contrast(c, bg) >= ratio:
            return c
    return toward


@dataclass
class Skin:
    name: str
    title: str
    description: str
    bg: str
    fg: str
    accent: str
    ok: str
    err: str
    dusk: str
    dark: bool = True
    # header accent per stage of the Great Work: loading, ready, thinking, writing
    stages: tuple[str, str, str, str] = ("#55534d", "#c9ced6", "#d9a93c", "#d24a32")
    border: str = ""            # Textual border style for header rule, sidebar, messages, cards ("" = the original look)
    glyph: str = "☤"            # in the header: the skin's planet / metal
    ornaments: tuple[str, str, str] = ("", "", "")   # before the sidebar titles (Plan, Background, Session)
    motto: str = "As above, so below."
    palette: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.palette:
            return
        bg, fg, ac = self.bg, self.fg, self.accent
        dark = self.dark
        edge = "#000000" if dark else "#5a4a36"
        text = lambda c, r: _readable(c, bg, r, fg)
        self.palette = {
            "bg": bg,
            "surface": _mix(bg, ac, 0.16 if dark else 0.12),      # header, prompt: the skin's colour
            "side": _mix(bg, ac, 0.06 if dark else 0.05),
            "panel": _mix(_mix(bg, fg, 0.10), ac, 0.08),
            "panel2": _mix(_mix(bg, fg, 0.07), ac, 0.06),
            "deep": _mix(bg, edge, 0.45 if dark else 0.08),
            "border": _mix(bg, ac, 0.40 if dark else 0.45),
            "scroll": _mix(bg, ac, 0.50),
            "accent": text(ac, 4.5), "warn": text(_mix(ac, fg, 0.18), 4.5),
            "ok": text(self.ok, 4.5), "ok_soft": text(_mix(self.ok, fg, 0.45), 6.0),
            "err": text(self.err, 4.5), "dusk": text(self.dusk, 4.5), "dusk_soft": text(_mix(self.dusk, fg, 0.4), 6.0),
            "fg": fg, "strong": _mix(fg, "#ffffff" if dark else "#000000", 0.35),
            "soft": text(_mix(fg, bg, 0.14), 9.0), "soft2": text(_mix(fg, bg, 0.22), 7.5),
            "dim": text(_mix(fg, bg, 0.42), 5.0), "hint": text(_mix(fg, bg, 0.55), 4.0),
        }


SKINS: dict[str, Skin] = {s.name: s for s in [
    Skin("lapis", "Lapis", "the original: gold and bronze on lapis ink",
         BASE["bg"], BASE["fg"], BASE["accent"], BASE["ok"], BASE["err"], BASE["dusk"],
         stages=("#7d8399", "#c9ced6", "#c8a04a", "#d0705f"), palette=dict(BASE)),
    Skin("smaragdina", "Smaragdina", "the Emerald Tablet: gold lettering on deep green",
         "#0b2219", "#e6efe0", "#e3bd3f", "#3fc785", "#ef7a5c", "#86c2b0",
         stages=("#5d6b63", "#cfd8cc", "#e3bd3f", "#ef7a5c"), border="double", glyph="☿",
         ornaments=("✦ ", "✦ ", "✦ "), motto="Quod est superius est sicut quod est inferius."),
    Skin("nigredo", "Nigredo", "the blackening: charcoal, ash and dull bronze",
         "#0a0a0a", "#d6d0c2", "#b08a52", "#8fae96", "#d06a5a", "#9a9faa",
         stages=("#4a4a4a", "#b8b8b8", "#b08a52", "#d06a5a"), border="heavy", glyph="♄",
         ornaments=("■ ", "■ ", "■ "), motto="Visita interiora terrae, rectificando invenies occultum lapidem."),
    Skin("albedo", "Albedo", "the whitening: silver and moonlight on slate",
         "#232b38", "#f2f5fa", "#c9d6e8", "#9fd6c8", "#f0968c", "#aebce0",
         stages=("#6b7484", "#f2f5fa", "#e3d08e", "#f0968c"), border="round", glyph="☽",
         ornaments=("○ ", "○ ", "○ "), motto="Solve et coagula."),
    Skin("citrinitas", "Citrinitas", "the yellowing: saffron gold on dark umber",
         "#2a1f08", "#f6ecd2", "#f2c230", "#b3d46e", "#f08254", "#c8aee6",
         stages=("#7a6a48", "#f6ecd2", "#f2c230", "#f08254"), border="thick", glyph="☉",
         ornaments=("☉ ", "☉ ", "☉ "), motto="Aurum nostrum non est aurum vulgi."),
    Skin("rubedo", "Rubedo", "the reddening: vermilion and gold on oxblood",
         "#2d0c12", "#f7e6e0", "#ff5a3c", "#e0b552", "#ff9a80", "#d8a77a",
         stages=("#7a4a52", "#f7e6e0", "#e0b552", "#ff5a3c"), border="wide", glyph="♂",
         ornaments=("◆ ", "◆ ", "◆ "), motto="Ignis et azoth tibi sufficiunt."),
    Skin("codex", "Codex", "a light page: sepia ink on parchment, vermilion rubrics",
         "#f4ecd8", "#2a2017", "#a8301a", "#2f6b40", "#9c2a14", "#55497a", dark=False,
         stages=("#8a7e6a", "#2a2017", "#8a6a0c", "#a8301a"), border="double", glyph="§",
         ornaments=("¶ ", "¶ ", "¶ "), motto="Ora, lege, lege, lege, relege, labora et invenies."),
]}
DEFAULT = "lapis"

# ── tool symbols ────────────────────────────────────────────────────────────────────────────────────────
# alchemical: the elements and principles (needs a font with the Alchemical Symbols block, e.g. Noto Sans
# Symbols); basic: only ☿ (Mercury = Hermes, the messenger), which nearly every font has; off: the originals.
ALCHEMICAL = {
    "terminal": "🜂", "ssh": "🜂", "process_manage": "🜍", "web_search": "🜁", "web_extract": "🜁", "browser": "🜁",
    "read_file": "🜄", "search_files": "🜄", "list_files": "🜄", "list_dir": "🜄",
    "write_file": "🜃", "replace_text": "🜃", "edit_file": "🜃", "patch": "🜃", "delete_text": "🜃",
    "memory": "🜔", "notes": "🜔", "todo_list": "☉", "delegate": "☿", "clarify": "☽",
    "skill_manage": "🜛", "skill_view": "🜛", "vision": "☼",
}
BASIC = {"delegate": "☿"}
SYMBOL_SETS = {"alchemical": ALCHEMICAL, "basic": BASIC, "off": {}}
SPINNERS = {"alchemical": "🜁🜂🜃🜄", "basic": "◐◓◑◒", "off": ""}


class _State:
    """Per-app state: what was there before any skin, so switching back is exact."""

    def __init__(self):
        self.css_sources: dict[str, str] = {}
        self.consts: dict[tuple[str, str], str] = {}
        self.emoji: dict[str, str] = {}
        self.skin = DEFAULT
        self.symbols = "basic"
        self.hint_base = ""
        self.frame = 0
        self.orig_hint = None
        self.titles: dict[int, str] = {}
        self.prompt_mark = None


def _ui_modules(app) -> list:
    pkg = type(app).__module__.rsplit(".", 1)[0]          # <package>.tui
    return [m for name, m in list(sys.modules.items()) if m is not None and name.startswith(pkg)]


def _translate(text: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return text
    rx = re.compile("|".join(re.escape(k) for k in mapping), re.I)
    return rx.sub(lambda m: mapping[m.group(0).lower()], text)


def _mapping(skin: Skin) -> dict[str, str]:
    return {BASE[k].lower(): v for k, v in skin.palette.items() if k in BASE and BASE[k].lower() != v.lower()}


def _menu_css(skin: Skin) -> str:
    """The skins menu: docked at the bottom, no dimming, so the skin being previewed is seen as it is."""
    p = skin.palette
    sel = _mix(p["surface"], p["accent"], 0.35)
    return f"""
ModalScreen#skins-menu {{ align: center bottom; background: transparent; }}
#skin-box {{ width: 100%; height: auto; max-height: 60%; border: {skin.border or 'round'} {p['accent']};
             background: {p['surface']}; padding: 0 2; }}
#skin-title {{ color: {p['strong']}; }}
#skin-symbols {{ color: {p['soft']}; }}
#skin-list {{ height: auto; max-height: 14; background: {p['surface']}; border: none; color: {p['soft']}; }}
#skin-list > .option-list--option-highlighted {{ background: {sel}; color: {p['strong']}; text-style: bold; }}
#skin-list:focus > .option-list--option-highlighted {{ background: {sel}; color: {p['strong']}; text-style: bold; }}
#skin-list > .option-list--option-hover {{ background: {_mix(p['surface'], p['accent'], 0.15)}; }}
"""


def _extra_css(skin: Skin) -> str:
    """What makes a skin more than a palette: a coloured header band with a rule under it, framed sidebar,
    message and card bars, all in the skin's border style. The original look (no border style) adds nothing."""
    if not skin.border:
        return _menu_css(skin)
    p, b = skin.palette, skin.border
    band = _mix(p["bg"], p["accent"], 0.30 if skin.dark else 0.22)
    return f"""
HeaderBar {{ height: 2; background: {band}; border-bottom: {b} {p['accent']}; }}
Sidebar {{ border-left: {b} {p['border']}; background: {p['side']}; }}
.side-title {{ color: {p['accent']}; text-style: bold; }}
UserMessage {{ border-left: {b} {p['accent']}; background: {_mix(p['bg'], p['accent'], 0.07)}; }}
.thinking {{ border-left: {b} {p['dusk']}; padding-left: 1; }}
.tool {{ border-left: {b} {p['border']}; padding-left: 1; }}
.tool.ok {{ border-left: {b} {p['ok']}; }}
.tool.failed {{ border-left: {b} {p['err']}; }}
#input-row {{ border-top: {b} {p['accent']}; background: {p['surface']}; }}
.dialog {{ border: {b} {p['accent']}; }}
""" + _menu_css(skin)


def _theme(skin: Skin) -> Theme:
    p = skin.palette
    return Theme(name=f"skin-{skin.name}", primary=p["accent"], secondary=p["ok"], accent=p["accent"],
                 warning=p["warn"], error=p["err"], success=p["ok"], background=p["bg"], surface=p["surface"],
                 panel=p["panel"], foreground=p["fg"], dark=skin.dark,
                 variables={"block-cursor-background": p["accent"], "block-cursor-foreground": p["bg"],
                            "input-selection-background": f"{p['accent']} 35%", "footer-key-foreground": p["accent"]})


def _tool_registry(app):
    pkg = type(app).__module__.split(".", 1)[0]
    for name in (f"{pkg}.tools.base", f"{pkg}.tools"):
        reg = getattr(sys.modules.get(name), "REGISTRY", None)
        if isinstance(reg, dict):
            return reg
    return {}


# ── applying a skin ─────────────────────────────────────────────────────────────────────────────────────
def apply(app, name: str, symbols: str | None = None) -> str:
    st: _State = app._skin_state
    skin = SKINS.get(name) or SKINS[DEFAULT]
    st.skin = skin.name
    if symbols in SYMBOL_SETS:
        st.symbols = symbols
    mapping = _mapping(skin)
    # 1. the stylesheet, colour by colour
    try:
        for key, original in st.css_sources.items():
            app.stylesheet.add_source(_translate(original, mapping), read_from=(key, ""))
        app.stylesheet.add_source(_extra_css(skin), read_from=("skins-extra.tcss", ""))
    except Exception:
        pass
    _ornaments(app, skin)
    # 2. colour constants of the UI modules (header, cards, sidebar)
    for (mod_name, attr), original in st.consts.items():
        mod = sys.modules.get(mod_name)
        if mod is not None:
            setattr(mod, attr, mapping.get(original.lower(), original))
    # 3. Textual's own widgets (inputs, scrollbars, menus) through a theme
    theme = _theme(skin)
    try:
        app.register_theme(theme)
        app.theme = theme.name
    except Exception:
        pass
    try:
        app.refresh_css(animate=False)
    except Exception:
        pass
    # 4. tool symbols
    reg = _tool_registry(app)
    table = SYMBOL_SETS[st.symbols]
    for tname, tool in reg.items():
        if hasattr(tool, "emoji"):
            tool.emoji = table.get(tname, st.emoji.get(tname, tool.emoji))
    _render_hint(app)
    try:
        app._refresh_header()
    except Exception:
        pass
    return skin.name


def _ornaments(app, skin: Skin) -> None:
    st: _State = app._skin_state
    try:
        mark = app.query_one("#prompt-mark")
        if st.prompt_mark is None:
            st.prompt_mark = str(getattr(mark, "content", "") or getattr(mark, "renderable", "") or "›")
        mark.update(st.prompt_mark if skin.glyph == "☤" else skin.glyph)
    except Exception:
        pass
    try:
        titles = list(app.query(".side-title"))
    except Exception:
        return
    for i, w in enumerate(titles):
        base = st.titles.setdefault(id(w), str(getattr(w, "content", "") or getattr(w, "renderable", "")))
        orn = skin.ornaments[i % 3] if any(skin.ornaments) else ""
        try:
            w.update(orn + base)
        except Exception:
            pass


def _save(app, key: str, value: str) -> None:
    pkg = type(app).__module__.split(".", 1)[0]
    try:
        config = sys.modules.get(f"{pkg}.config") or __import__(f"{pkg}.config", fromlist=["set_value"])
        path = Path(app.cfg.get("_path") or config.home() / "config.yaml")
        config.set_value(path, key, value)
        ui = app.cfg.setdefault("ui", {})
        ui[key.split(".", 1)[1]] = value
    except Exception:
        pass


# ── header: its accent follows the stage of the Work ────────────────────────────────────────────────────
def _stage(app, status: str, busy: bool) -> int:
    if status in ("loading", "starting"):
        return 0
    if not busy:
        return 1
    hint = str(getattr(app._skin_state, "hint_base", "") or getattr(app, "status_text", ""))
    return 3 if hint.startswith("Writing") else 2


def _wrap_header(app) -> None:
    for mod in _ui_modules(app):
        cls = getattr(mod, "HeaderBar", None)
        fn = getattr(cls, "render_state", None)
        if cls is None or fn is None or getattr(fn, "_skinned", False):
            continue

        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            sig = None

        def render_state(self, *args, __fn=fn, __mod=mod, __sig=sig, **kw):
            a = getattr(self.app, "_skin_state", None)
            if a is None:
                return __fn(self, *args, **kw)
            try:
                vals = dict(__sig.bind(self, *args, **kw).arguments) if __sig else dict(kw)
            except TypeError:
                vals = dict(kw)
            skin = SKINS.get(a.skin, SKINS[DEFAULT])
            accent = skin.palette["accent"]
            stage = skin.stages[_stage(self.app, str(vals.get("status", "")), bool(vals.get("busy")))]
            swapped = [k for k, v in vars(__mod).items() if isinstance(v, str) and v.lower() == accent.lower()
                       and k.isupper()]
            for k in swapped:
                setattr(__mod, k, stage)
            upd = self.update

            def update(content="", *a2, **k2):
                plain = getattr(content, "plain", None)
                if plain is not None and "☤" in plain[:4] and skin.glyph != "☤":
                    content = content.copy()
                    content.plain = plain.replace("☤", skin.glyph, 1)
                return upd(content, *a2, **k2)
            self.update = update
            try:
                return __fn(self, *args, **kw)
            finally:
                self.update = upd
                for k in swapped:
                    setattr(__mod, k, accent)

        render_state._skinned = True
        cls.render_state = render_state


# ── hint line: its colour, and a turning symbol while thinking or writing ──────────────────────────────
def _render_hint(app) -> None:
    st: _State = app._skin_state
    text = st.hint_base
    if st.orig_hint is None:
        return
    spin = SPINNERS.get(st.symbols, "")
    if spin and (text.startswith("Thinking") or text.startswith("Writing")):
        text = f"{spin[st.frame % len(spin)]} {text}"
    st.orig_hint(text)
    try:
        hint = SKINS.get(st.skin, SKINS[DEFAULT]).palette["hint"]
        app.query_one("#hint").update(Text(text, style=hint))
    except Exception:
        pass


def _wrap_hint(app) -> None:
    st: _State = app._skin_state
    orig = getattr(app, "_hint", None)
    if orig is None or getattr(orig, "_skinned", False):
        return
    st.orig_hint = orig

    def _hint(text: str) -> None:
        st.hint_base = text
        _render_hint(app)
    _hint._skinned = True
    app._hint = _hint

    def tick():
        if st.hint_base.startswith(("Thinking", "Writing")) and SPINNERS.get(st.symbols):
            st.frame += 1
            _render_hint(app)
    try:
        app.set_interval(0.3, tick)
    except Exception:
        pass


# ── the menu ────────────────────────────────────────────────────────────────────────────────────────────
def _swatch(skin: Skin) -> Text:
    p = skin.palette
    t = Text()
    for k in ("bg", "surface", "accent", "ok", "err", "fg"):
        t.append("██", style=p[k])
    t.append(f"  {skin.title:<11}", style="bold")
    t.append(skin.description, style="default")
    return t


class SkinScreen(ModalScreen):
    """Up/down previews a skin at once, Enter keeps it, Esc goes back to the one you had; s: symbols."""
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("s", "symbols", "Symbols")]
    DEFAULT_CSS = """
    #skin-title { margin-bottom: 1; }
    #skin-symbols { margin-top: 1; }
    """

    def __init__(self, app_ref):
        super().__init__(id="skins-menu")
        self.app_ref = app_ref
        st = app_ref._skin_state
        self.start = (st.skin, st.symbols)

    def compose(self):
        with Vertical(id="skin-box"):
            yield Static("Skins — ↑↓ preview · Enter keep · Esc cancel · s symbols", id="skin-title")
            yield OptionList(*[Option(_swatch(s), id=s.name) for s in SKINS.values()], id="skin-list")
            yield Static("", id="skin-symbols")

    def on_mount(self) -> None:
        ol = self.query_one("#skin-list", OptionList)
        ol.highlighted = list(SKINS).index(self.app_ref._skin_state.skin) if self.app_ref._skin_state.skin in SKINS else 0
        ol.focus()
        self._show_symbols()

    def _show_symbols(self) -> None:
        sym = self.app_ref._skin_state.symbols
        sample = {"alchemical": "🜂 terminal 🜁 web 🜄 read 🜃 write 🜔 notes ☿ delegate",
                  "basic": "☿ delegate, other tools unchanged", "off": "the original icons"}[sym]
        self.query_one("#skin-symbols", Static).update(f"Symbols ({sym}): {sample}")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id:
            apply(self.app_ref, event.option.id)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        st = self.app_ref._skin_state
        _save(self.app_ref, "ui.skin", st.skin)
        _save(self.app_ref, "ui.skin_symbols", st.symbols)
        self.dismiss(st.skin)

    def action_symbols(self) -> None:
        st = self.app_ref._skin_state
        order = list(SYMBOL_SETS)
        apply(self.app_ref, st.skin, order[(order.index(st.symbols) + 1) % len(order)])
        self._show_symbols()

    def action_cancel(self) -> None:
        apply(self.app_ref, *self.start)
        self.dismiss(None)


def open_menu(app) -> None:
    def done(result):
        if result:
            _line(app, f"Skin: {SKINS[result].title} (saved as ui.skin in config.yaml)", "ok")
    app.push_screen(SkinScreen(app), done)


def _line(app, text: str, tone: str = "info") -> None:
    try:
        app._line(text, tone)
    except Exception:
        pass


def command(app, arg: str) -> None:
    """/skin: the menu · /skin <name>: switch and save · /skin list · /skin symbols alchemical|basic|off"""
    words = arg.split()
    if not words:
        open_menu(app)
    elif words[0] == "list":
        cur = app._skin_state.skin
        _line(app, "Skins: " + ", ".join(("▸ " if n == cur else "") + n for n in SKINS) + " · /skin <name>", "help")
    elif words[0] == "symbols" and len(words) > 1 and words[1] in SYMBOL_SETS:
        apply(app, app._skin_state.skin, words[1])
        _save(app, "ui.skin_symbols", words[1])
        _line(app, f"Symbols: {words[1]}", "ok")
    elif words[0] in SKINS:
        apply(app, words[0])
        _save(app, "ui.skin", words[0])
        _line(app, f"Skin: {SKINS[words[0]].title}", "ok")
    else:
        _line(app, "Usage: /skin (menu, also F8) · /skin <" + "|".join(SKINS) + "> · /skin list · "
                   "/skin symbols alchemical|basic|off", "error")


# ── installing into the running app ─────────────────────────────────────────────────────────────────────
def install(app) -> None:
    """Called once from the app's on_mount."""
    if getattr(app, "_skin_state", None) is not None:
        return
    st = app._skin_state = _State()
    for key, src in list(getattr(app.stylesheet, "source", {}).items()):
        path = key[0] if isinstance(key, tuple) else key
        if isinstance(path, str) and path.endswith(".tcss"):
            st.css_sources[path] = getattr(src, "content", "")
    st.css_sources = {k: v for k, v in st.css_sources.items() if v}
    base = {v.lower() for v in BASE.values()}
    for mod in _ui_modules(app):
        if mod.__name__ == __name__:
            continue
        for attr, val in list(vars(mod).items()):
            if attr.isupper() and isinstance(val, str) and val.lower() in base:
                st.consts[(mod.__name__, attr)] = val
    for tname, tool in _tool_registry(app).items():
        if hasattr(tool, "emoji"):
            st.emoji[tname] = tool.emoji
    _wrap_header(app)
    _wrap_hint(app)
    try:
        app.bind("f8", "skins", description="Skins")
    except Exception:
        pass
    app.action_skins = lambda: open_menu(app)
    ui = app.cfg.get_path("ui", {}) if hasattr(app.cfg, "get_path") else {}
    symbols = str(ui.get("skin_symbols") or "basic")
    apply(app, str(ui.get("skin") or DEFAULT), symbols if symbols in SYMBOL_SETS else "basic")
    if ui.get("skin_tagline", True):
        sk = SKINS.get(app._skin_state.skin, SKINS[DEFAULT])
        _line(app, f"{sk.glyph}  {sk.motto}", "help")
