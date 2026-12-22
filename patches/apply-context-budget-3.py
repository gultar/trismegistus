"""Context budget for Trismegistus (agent.compact_at), applied to your own code.

1. Checks every edit against your files first. If one does not fit exactly, it stops and writes nothing.
2. Saves your code for rollback (`trismeg --rollback latest` undoes) and runs the tests.
3. Writes the edits, runs the tests again; if any test fails that passed before, puts every file back.
4. Edits ~/.trismegistus/config.yaml (saved first: `trismeg --rollback config` undoes): compact_at 80000,
   max_tokens = server.ctx_size - 80000, and removes model.context_length (Trismegistus always uses the
   server's real context), compress_at and reply_reserve. server.ctx_size is not changed.

Run with Trismegistus's own Python:  <venv>/bin/python apply-context-budget-3.py [project folder]"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else Path.home() / "Documents" / "trismegistus"
COMPACT_AT = 80000
MARK = "def _compact_at(self, ctx_len: int)"

# ── code edits: (file, old text, new text); each old text must be in the file exactly once ──────────
EDITS = [
    ("trismegistus/agent.py",
     """        share = float(self.cfg.get_path("agent.compress_at", 0.8) or 0.8)
        reserve = self.cfg.get_path("agent.reply_reserve", "auto")
        if reserve in (None, "auto"):
            budget = int(loopguard.settings(self.cfg).get("thinking_budget") or 0) or 6144
            reserve = min(budget + 2048, int(ctx_len * 0.35))
        limit = int(min(share * ctx_len, ctx_len - int(reserve)))
""",
     """        limit = self._compact_at(ctx_len)
        if limit is None:
            share = float(self.cfg.get_path("agent.compress_at", 0.8) or 0.8)
            reserve = self.cfg.get_path("agent.reply_reserve", "auto")
            if reserve in (None, "auto"):
                budget = int(loopguard.settings(self.cfg).get("thinking_budget") or 0) or 6144
                reserve = min(budget + 2048, int(ctx_len * 0.35))
            limit = int(min(share * ctx_len, ctx_len - int(reserve)))
"""),
    ("trismegistus/agent.py",
     """    def save(self) -> None:
""",
     """    def _compact_at(self, ctx_len: int) -> Optional[int]:
        \"\"\"agent.compact_at as a prompt size in tokens: a number above 1 is tokens (80000), one up to 1 a
        share of the context (0.8). None when unset/auto (compress_at and reply_reserve apply). Kept
        between 20 % of the context and the context minus 4096, so a reply always has some room.\"\"\"
        raw = self.cfg.get_path("agent.compact_at", "auto")
        if raw in (None, "", "auto"):
            return None
        value = float(raw)
        tokens = int(value * ctx_len) if value <= 1 else int(value)
        return max(int(ctx_len * 0.2), min(tokens, ctx_len - 4096))

    def save(self) -> None:
"""),
    ("trismegistus/agent.py",
     """                      finish=turn.finish_reason)
        return turn
""",
     """                      finish="context" if self._hit_context_end(turn, ctx_len) else turn.finish_reason)
        return turn

    def _hit_context_end(self, turn: Turn, ctx_len: int) -> bool:
        \"\"\"True when a reply stopped with finish_reason "length" because the context was full, not because
        it reached model.max_tokens (llama-server reports both as "length").\"\"\"
        if turn.finish_reason != "length":
            return False
        try:
            cap = int(self.cfg.get_path("model.max_tokens", 16384) or 0)
        except (TypeError, ValueError):
            cap = 0
        if cap > 0 and turn.completion_tokens >= cap - 1:
            return False
        if turn.prompt_tokens:
            return turn.prompt_tokens + turn.completion_tokens >= ctx_len - 256
        return bool(turn.completion_tokens) or cap <= 0
"""),
    ("trismegistus/tui/app.py",
     """        if finish == "length":
            self._line("The reply hit max_tokens and was cut off (raise model.max_tokens in config.yaml).", "error")
""",
     """        if finish == "length":
            self._line("The reply hit max_tokens and was cut off (raise model.max_tokens in config.yaml).", "error")
        elif finish == "context":
            self._line(f"The reply used all the room left in the {ctx_len:,}-token context and was cut off. "
                       "Room for a reply = context - agent.compact_at: lower agent.compact_at for longer replies.",
                       "error")
"""),
    ("trismegistus/default_config.yaml",
     """  context_length: 64000              # must match server.ctx_size
""",
     """  # Fallback only: Trismegistus uses the context llama-server really has (server.ctx_size, or what
  # the context search found, or what an external server reports). No need to set it.
  context_length: 64000
"""),
    ("trismegistus/default_config.yaml",
     """  max_tokens: 16384                  # per reply (thinking + answer)
""",
     """  # Longest reply (thinking + answer), in tokens. Keep it at most context - agent.compact_at: past
  # that, the end of the context stops a reply first and this setting changes nothing.
  max_tokens: 16384
"""),
    ("trismegistus/default_config.yaml",
     """  compress_at: 0.8                   # share of the context the prompt may fill
""",
     """  # How the context is shared. The prompt (system prompt, conversation, tool output) and the next
  # reply (thinking + answer) must fit in it together. compact_at is the largest prompt: past it,
  # Trismegistus trims or summarizes. What is left is the room for each reply:
  #   context 100000, compact_at 80000  ->  prompt up to 80000, replies up to 20000 tokens
  # Higher = more history kept, shorter replies. Tokens (80000) or a share (0.8). auto: the two
  # settings below decide instead.
  compact_at: auto
  compress_at: 0.8                   # (compact_at: auto) share of the context the prompt may fill
"""),
]

TEST_FILE = "tests/test_context_budget.py"
TEST = '''"""agent.compact_at sets the largest prompt; the rest of the context is the room for each reply.
A reply cut by the end of the context is reported as such, not as max_tokens."""
from trismegistus.agent import Agent
from trismegistus.config import load_config
from trismegistus.llm import Turn


class UI:
    def __init__(self):
        self.events = []

    def event(self, kind, **data):
        self.events.append((kind, data))


def _agent(tmp_path, ctx=100000, compact_at=80000, max_tokens=20000):
    cfg = load_config(str(tmp_path / "none.yaml"))
    cfg["model"]["context_length"] = ctx
    cfg["model"]["max_tokens"] = max_tokens
    cfg["agent"]["compact_at"] = compact_at
    return Agent(cfg, UI(), cwd=str(tmp_path))


def test_compact_at_in_tokens_or_share(tmp_path):
    assert _agent(tmp_path)._limits(100000)[0] == 80000
    assert _agent(tmp_path, compact_at=0.8)._limits(100000)[0] == 80000
    assert _agent(tmp_path, compact_at=99999)._limits(100000)[0] == 100000 - 4096
    assert _agent(tmp_path, compact_at=1000)._limits(100000)[0] == 20000


def test_compact_at_auto_keeps_the_old_settings(tmp_path):
    a = _agent(tmp_path, ctx=64000, compact_at="auto")
    a.cfg["agent"]["compress_at"] = 0.8
    a.cfg["agent"]["reply_reserve"] = 1000
    assert a._limits(64000)[0] == int(0.8 * 64000)


def test_context_end_vs_max_tokens(tmp_path):
    a = _agent(tmp_path)
    assert a._hit_context_end(Turn(finish_reason="length", prompt_tokens=85000, completion_tokens=14900), 100000)
    assert not a._hit_context_end(Turn(finish_reason="length", prompt_tokens=30000, completion_tokens=20000), 100000)
    assert not a._hit_context_end(Turn(finish_reason="stop", prompt_tokens=99000, completion_tokens=999), 100000)
'''

# ── config.yaml ──────────────────────────────────────────────────────────────────────────────────────
def plan(ctx: int) -> tuple[dict, dict]:
    """Notes and values for a server context of *ctx* tokens."""
    notes = {
    ("server", "ctx_size"): ["# The context window, in tokens: llama-server's -c. The one place it is set."],
    ("model", "max_tokens"): [
        "# Longest reply (thinking + answer). Keep it at most context - agent.compact_at: past that, the",
        "# end of the context stops a reply first and this setting changes nothing.",
    ],
    ("agent", "compact_at"): [
        "# Largest prompt before Trismegistus trims or summarizes. The rest of the context is the room",
        f"# for each reply: context {ctx:,} - compact_at {COMPACT_AT:,} = replies up to {ctx - COMPACT_AT:,} tokens.",
        "# Higher = more history kept, shorter replies. Tokens (80000) or a share of the context (0.8).",
    ],
    }
    values = {("model", "max_tokens"): str(ctx - COMPACT_AT), ("agent", "compact_at"): str(COMPACT_AT),
              ("server", "ctx_size"): str(ctx)}
    return notes, values


REMOVE = {("agent", "compress_at"), ("agent", "reply_reserve"), ("model", "context_length")}
OLD_NOTES = {"# Set to the server's real context at every start (equal to server.ctx_size).",
             "# Context window llama-server is started with (-c), in tokens."}


def edit_config(text: str) -> str:
    import yaml
    ctx = int((yaml.safe_load(text) or {}).get("server", {}).get("ctx_size") or 0)
    if ctx <= COMPACT_AT + 4096:
        raise SystemExit(f"server.ctx_size is {ctx}: it must be well above compact_at {COMPACT_AT}. Config not changed.")
    NOTES, VALUES = plan(ctx)
    out: list[str] = []
    section, done, heads = None, set(), {}
    all_notes = {n.strip() for notes in NOTES.values() for n in notes} | OLD_NOTES
    all_notes |= {n for n in all_notes if n.startswith("# for each reply")}
    for line in text.splitlines():
        head = re.match(r"^([A-Za-z_][\w-]*):\s*(#.*)?$", line)
        if head:
            section = head.group(1)
            out.append(line)
            heads[section] = len(out)
            continue
        if line.strip() in all_notes or line.strip().startswith("# for each reply: context "):
            continue                                  # notes from an earlier run are written again below
        m = re.match(r"^(\s+)([A-Za-z_][\w-]*):", line)
        if m and section and len(m.group(1)) == 2:
            key = (section, m.group(2))
            if key in REMOVE:
                continue
            if key in VALUES:
                out += ["  " + n for n in NOTES[key]] + [f"  {key[1]}: {VALUES[key]}"]
                done.add(key)
                continue
        out.append(line)
    for key in VALUES:
        if key in done:
            continue
        sec, name = key
        block = ["  " + n for n in NOTES[key]] + [f"  {name}: {VALUES[key]}"]
        if sec in heads:
            i = heads[sec]
            out[i:i] = block
            heads = {s: (p + len(block) if p > i else p) for s, p in heads.items()}
        else:
            out += ["", f"{sec}:"] + block
    new = "\n".join(out) + "\n"
    yaml.safe_load(new)
    return new


# ── tests ────────────────────────────────────────────────────────────────────────────────────────────
def failing_tests() -> set[str] | None:
    """Names of the failing tests, or None when pytest is not installed."""
    try:
        import pytest  # noqa: F401
    except ImportError:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "r.txt"
        subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rf",
                        str(ROOT / "tests")], cwd=ROOT, stdout=report.open("w"), stderr=subprocess.STDOUT)
        text = report.read_text(errors="replace")
    return {line.split(" ", 2)[1] for line in text.splitlines() if line.startswith(("FAILED ", "ERROR "))}


def smoke() -> bool:
    """Without pytest: every edited module compiles and imports, and the new checks pass."""
    code = ("import sys; sys.path.insert(0, %r)\n"
            "import trismegistus.agent, trismegistus.tui.app, tempfile, pathlib, types\n"
            "ns = {}; exec(open(%r).read(), ns)\n"
            "for name in [n for n in ns if n.startswith('test_')]:\n"
            "    with tempfile.TemporaryDirectory() as d: ns[name](pathlib.Path(d))\n"
            "print('ok')\n") % (str(ROOT), str(ROOT / TEST_FILE))
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout[-2000:] + r.stderr[-2000:])
    return r.returncode == 0


def main() -> int:
    if not (ROOT / "trismegistus" / "agent.py").is_file():
        print(f"No Trismegistus code in {ROOT}. Nothing changed.")
        return 1
    files = {f for f, _, _ in EDITS} | {TEST_FILE}
    original = {f: ((ROOT / f).read_text(encoding="utf-8") if (ROOT / f).is_file() else None) for f in files}

    if MARK in original["trismegistus/agent.py"]:
        print("The code edits are already in place; only the config is updated.")
        code_done = True
    else:
        code_done = False
        new = dict(original)
        for f, old, rep in EDITS:
            count = new[f].count(old)
            if count != 1:
                print(f"Stopped, nothing changed: {f} has {count} copies of the text this edit replaces "
                      f"(expected 1). First line: {old.splitlines()[0].strip()!r}")
                return 1
            new[f] = new[f].replace(old, rep)
        new[TEST_FILE] = TEST

    if not code_done:
        from trismegistus.rollback import snapshot_code
        snapshot_code(ROOT)
        print("Running the tests before the change (a minute or two)…")
        before = failing_tests()
        for f, text in new.items():
            (ROOT / f).write_text(text, encoding="utf-8")
        if before is None:
            ok, detail = smoke(), "pytest not installed: compile, import and the new checks"
        else:
            print("Running the tests after the change…")
            after = failing_tests()
            broken = sorted(after - before)
            ok = not broken
            detail = (f"tests: no new failures ({len(after)} failing before and after)" if ok
                      else "new failures: " + ", ".join(broken))
        if not ok:
            for f, text in original.items():
                path = ROOT / f
                if text is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(text, encoding="utf-8")
            print(f"Put every file back, nothing changed: {detail}")
            return 1
        print(f"Code updated ({detail}).")

    from trismegistus.config import home
    from trismegistus.rollback import snapshot_config
    import yaml
    cfg = home() / "config.yaml"
    snapshot_config(cfg)
    cfg.write_text(edit_config(cfg.read_text(encoding="utf-8")), encoding="utf-8")
    snapshot_config(cfg)
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    print(f"{cfg}: ctx_size {data['server']['ctx_size']} (the only context setting now), compact_at "
          f"{data['agent']['compact_at']}, max_tokens {data['model']['max_tokens']} (= the room left for a reply); "
          "model.context_length, compress_at, reply_reserve removed.")
    print("Restart trismeg. Undo: trismeg --rollback latest (code), trismeg --rollback config (config).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
