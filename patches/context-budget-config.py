"""One-time edit of ~/.trismegistus/config.yaml for the context budget (compact_at):

  server.ctx_size 100000, model.context_length 100000, model.max_tokens auto, agent.compact_at 80000,
  with comments that say how they fit together; agent.compress_at and agent.reply_reserve are removed
  (compact_at replaces them). Every other line is kept as it is.

The current file is saved first: `trismeg --rollback config` puts it back."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

from trismegistus.config import home
from trismegistus.rollback import snapshot_config

CTX, COMPACT_AT = 100000, 80000

NOTES = {
    ("server", "ctx_size"): ["# Context window llama-server is started with (-c), in tokens."],
    ("model", "context_length"): ["# Set to the server's real context at every start (equal to server.ctx_size)."],
    ("model", "max_tokens"): [
        "# Longest reply (thinking + answer). auto = no cap: a reply may use all the room the prompt",
        "# leaves, at least context - agent.compact_at. A number lower than that stops replies earlier.",
    ],
    ("agent", "compact_at"): [
        "# Largest prompt before Trismegistus trims or summarizes. The rest of the context is the room",
        f"# for each reply: context {CTX:,} - compact_at {COMPACT_AT:,} = replies up to {CTX - COMPACT_AT:,} tokens.",
        "# Higher = more history kept, shorter replies. Tokens (80000) or a share of the context (0.8).",
    ],
}
VALUES = {("server", "ctx_size"): str(CTX), ("model", "context_length"): str(CTX),
          ("model", "max_tokens"): "auto", ("agent", "compact_at"): str(COMPACT_AT)}
REMOVE = {("agent", "compress_at"), ("agent", "reply_reserve")}


def edit(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    section = None
    done: set = set()
    sections_seen: dict[str, int] = {}
    for line in lines:
        head = re.match(r"^([A-Za-z_][\w-]*):\s*(#.*)?$", line)
        if head:
            section = head.group(1)
            out.append(line)
            sections_seen[section] = len(out)
            continue
        m = re.match(r"^(\s+)([A-Za-z_][\w-]*):", line)
        if m and section and len(m.group(1)) == 2:
            key = (section, m.group(2))
            if key in REMOVE:
                continue
            if key in VALUES:
                while out and out[-1].strip() in {n.strip() for n in NOTES.get(key, [])}:
                    out.pop()            # run twice: the notes are not doubled
                out += ["  " + n for n in NOTES.get(key, [])]
                out.append(f"  {key[1]}: {VALUES[key]}")
                done.add(key)
                continue
        out.append(line)
    for key in VALUES:                    # keys the file did not have yet
        if key in done:
            continue
        sec, name = key
        block = ["  " + n for n in NOTES.get(key, [])] + [f"  {name}: {VALUES[key]}"]
        if sec in sections_seen:
            i = sections_seen[sec]
            out[i:i] = block
            for s, pos in sections_seen.items():
                if pos > i:
                    sections_seen[s] = pos + len(block)
        else:
            out += ["", f"{sec}:"] + block
    new = "\n".join(out) + "\n"
    yaml.safe_load(new)                   # never write a file that no longer parses
    return new


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else home() / "config.yaml"
    snapshot_config(path)
    new = edit(path.read_text(encoding="utf-8"))
    path.write_text(new, encoding="utf-8")
    snapshot_config(path)
    data = yaml.safe_load(new)
    print(f"{path}: ctx_size {data['server']['ctx_size']}, context_length {data['model']['context_length']}, "
          f"max_tokens {data['model']['max_tokens']}, compact_at {data['agent']['compact_at']} "
          f"(compress_at, reply_reserve removed). Undo: trismeg --rollback config")
    return 0


if __name__ == "__main__":
    sys.exit(main())
