"""No length limit on notes, in the code, the config or the prompts. Works on any Trismegistus version:
it looks for the limits by their shape, changes only those lines, and keeps the rest of every file.

- notes tool: the "Too long" check on a note is removed; its character constants (MAX_CHARS, PROMPT_CHARS)
  and the matching config keys (agent.note_chars, agent.notes_prompt_chars) become unlimited
- project notes: no character cut when loaded, no word target, no reply cap when written
- prompts (and your own copies in ~/.trismegistus/prompts): any "up to … characters", "max … characters",
  "short", "one or two lines", "be brief", "stay under N words" about notes is removed
Usage: python notes_nolimit.py /path/to/trismegistus   (safe to run again; originals kept as *.before-notes-nolimit)"""
import ast
import os
import py_compile
import re
import shutil
import sys
from pathlib import Path

UNLIMITED = "10**15  # no limit"
CHANGED: list[str] = []


def _backup(p: Path) -> None:
    b = p.with_name(p.name + ".before-notes-nolimit")
    if not b.exists():
        shutil.copy2(p, b)


def _write(path: Path, old: str, new: str, what: str) -> None:
    if new == old:
        return
    _backup(path)
    path.write_text(new, encoding="utf-8")
    if path.suffix == ".py":
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            path.write_text(old, encoding="utf-8")
            raise SystemExit(f"ERROR: {path} did not compile after the change, restored: {exc}")
    CHANGED.append(f"{path}: {what}")


def _remove_blocks(path: Path, want, what: str) -> None:
    if not path.is_file():
        return
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    parent = {}
    for p in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(p, field, None)
            if isinstance(block, list):              # (a lambda's body is an expression, not a block)
                for child in block:
                    parent[child] = block
    spans = []
    for n in ast.walk(tree):
        if isinstance(n, ast.If) and want(n):
            siblings = parent.get(n, [])
            alone = len(siblings) == 1          # the only statement: leave a 'pass'
            spans.append((n.lineno - 1, n.end_lineno, n.col_offset, alone))
    if not spans:
        return
    lines = src.splitlines(keepends=True)
    for a, b, col, alone in sorted(spans, reverse=True):
        lines[a:b] = [" " * col + "pass\n"] if alone else []
    _write(path, src, "".join(lines), what.format(n=len(spans)))


def _is_char_limit(node: ast.AST) -> bool:
    """`len(x) > <something named …char… or …cap…>`"""
    if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Gt, ast.GtE))):
        return False
    left, right = node.left, node.comparators[0]
    if not (isinstance(left, ast.Call) and isinstance(left.func, ast.Name) and left.func.id == "len"):
        return False
    name = ast.unparse(right).lower()
    return "char" in name or "cap" in name


def drop_rejections(path: Path) -> None:
    """Remove `if len(text) > <char limit>: return error(...)` blocks (a note refused for its length)."""
    _remove_blocks(path, lambda n: not n.orelse and _is_char_limit(n.test)
                   and all(isinstance(s, ast.Return) for s in n.body), "removed {n} 'too long' check(s)")


NOTES_LIMIT = re.compile(r"prompt_chars|load_cap|note", re.I)   # only the notes' own limits, never tool output caps


def drop_cuts(path: Path) -> None:
    """Remove `if len(text) > <notes limit>: text = <shortened>` blocks (notes cut before they are shown)."""
    _remove_blocks(path, lambda n: not n.orelse and _is_char_limit(n.test)
                   and bool(NOTES_LIMIT.search(ast.unparse(n.test.comparators[0])))
                   and all(isinstance(s, (ast.Assign, ast.AugAssign)) for s in n.body), "removed {n} text cut(s)")


def unlimited_constants(path: Path, names: tuple[str, ...]) -> None:
    if not path.is_file():
        return
    src = path.read_text(encoding="utf-8")
    new = src
    for name in names:
        new = re.sub(rf"^({name}\s*=\s*)\d[\d_]*(\s*#.*)?$", rf"\g<1>{UNLIMITED}", new, flags=re.M)
    _write(path, src, new, "character constants " + ", ".join(names) + " → unlimited")


def sub(path: Path, pattern: str, repl, what: str, flags: int = re.M) -> None:
    if not path.is_file():
        return
    src = path.read_text(encoding="utf-8")
    new = re.sub(pattern, repl, src, flags=flags)
    _write(path, src, new, what)


def config_keys(path: Path) -> None:
    """agent.note_chars / agent.notes_prompt_chars / project notes word and token caps → unlimited."""
    sub(path, r"^(\s+(?:note_chars|notes_prompt_chars):\s*)\d[\d_]*(.*)$", r"\g<1>1000000000000000  # no limit",
        "note_chars / notes_prompt_chars → unlimited")


def prompt_changes(md: Path) -> None:
    if not md.is_dir():
        return
    for f in sorted(md.glob("*notes*.md")):
        sub(f, r"\s*\((?:max|at most|up to)\s+[\d,]+\s+characters\)", "", "'(max N characters)' removed")
        sub(f, r"[,;]?\s*(?:up to|at most|max(?:imum)?\.?)\s+(?:a few thousand|[\d,]+)\s+characters", "",
            "character limit wording removed")
        sub(f, r"(\. )?One or two lines each(?: \(\))?; update", lambda m: m.group(1) + "Update" if m.group(1) else "update",
            "'one or two lines' removed")
        sub(f, r"\bshort notes you\b", "notes you", "'short' removed", flags=re.M)
        sub(f, r"^Short notes you wrote", "Notes you wrote", "'Short notes' removed")
        sub(f, r", long text \(files\) or", " or", "'not for long text' removed")
        sub(f, r"Stay under \{\{limit\}\} words\. ?", "", "word limit removed")
        sub(f, r"Be brief: facts", "Facts", "'Be brief' removed")


def tag_build(root: Path, tag: str) -> None:
    """Add this update's name to the BUILD label shown at the top of Trismegistus (once)."""
    init = Path(root) / "trismegistus" / "__init__.py"
    if not init.is_file():
        return
    src = init.read_text(encoding="utf-8")
    m = re.search(r'^BUILD = "([^"]*)"', src, flags=re.M)
    if not m or tag in m.group(1):
        return
    init.write_text(src[:m.start()] + f'BUILD = "{m.group(1)} + {tag}"' + src[m.end():], encoding="utf-8")
    print(f"version label: {m.group(1)} + {tag}")


def main(root: str) -> int:
    root = Path(root)
    pkg = root / "trismegistus"
    if not (pkg / "tools" / "notes.py").is_file():
        print("ERROR: no", pkg / "tools" / "notes.py", "- nothing changed")
        return 1
    notes = pkg / "tools" / "notes.py"
    drop_rejections(notes)
    unlimited_constants(notes, ("MAX_CHARS", "PROMPT_CHARS"))
    sub(notes, r'f?"The note: one or two lines, at most \{MAX_CHARS\} characters\."', '"The note."',
        "length removed from the tool description")
    for py in sorted(pkg.rglob("*.py")):
        if py.name in ("notes.py", "projectnotes.py", "prompts.py", "agent.py"):
            drop_cuts(py)
    unlimited_constants(pkg / "projectnotes.py", ("LOAD_CAP",))
    sub(pkg / "agent.py", r"max_tokens = int\(limit \* 2\.2\) \+ 400", "max_tokens = -1  # no length limit",
        "no reply cap on the full project notes")
    sub(pkg / "agent.py", r'max_tokens = int\(self\.cfg\.get_path\("agent\.project_notes_delta_tokens", \d+\)\)',
        "max_tokens = -1  # no length limit", "no reply cap on project notes updates")
    config_keys(pkg / "default_config.yaml")
    home = Path(os.environ.get("TRISMEGISTUS_HOME") or Path.home() / ".trismegistus").expanduser()
    config_keys(home / "config.yaml")
    prompt_changes(pkg / "prompts")
    prompt_changes(home / "prompts")
    sub(root / "tests" / "test_projectnotes.py", r'assert seen\["max_tokens"\] <= \d+', 'assert seen["max_tokens"] == -1',
        "test expects no reply cap")
    sub(root / "tests" / "test_notes.py", r'assert "Too long" in _call\(a, "notes", text="x" \* 400\)\["error"\]',
        'assert _call(a, "notes", text="x" * 400)["added"]', "test expects long notes to be accepted")
    tag_build(root, "notes-nolimit")
    print("\n".join(CHANGED) if CHANGED else "nothing left to change: no length limits found")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
