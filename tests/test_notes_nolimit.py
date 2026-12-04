"""No length limit on notes: a very long note is accepted and kept; PROJECT_NOTES.md goes into the prompt whole."""
import json

from trismegistus import projectnotes
from trismegistus.config import load_config
from trismegistus.tools import REGISTRY
from trismegistus.tools.base import ToolContext


def test_very_long_note_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    ctx = ToolContext(cfg=load_config(str(tmp_path / "none.yaml")), home=tmp_path / "home", cwd=str(proj), session_id="s")
    long = " ".join(f"fact{i}" for i in range(12000))           # ~90,000 characters
    out = json.loads(REGISTRY["notes"].handler({"text": long}, ctx))
    assert "error" not in out
    listed = json.dumps(json.loads(REGISTRY["notes"].handler({"action": "list"}, ctx)))
    assert "fact0 " in listed and "fact11999" in listed


def test_project_notes_are_not_cut(tmp_path):
    p = tmp_path / "PROJECT_NOTES.md"
    body = "# Project\n\n## Done so far\n" + "".join(f"- step {i} " + "x" * 80 + "\n" for i in range(3000))
    p.write_text(body, encoding="utf-8")
    text = projectnotes.for_prompt(p)
    assert "shortened" not in text and "step 2999" in text and len(text) > 250000
