"""The model is told today's date, and told again when the day changes mid-conversation."""
import asyncio
import datetime as dt

from trismegistus import agent as agent_mod
from trismegistus.agent import Agent
from trismegistus.config import load_config
from trismegistus.llm import Turn
from trismegistus.prompts import DATE_RE, date_line


class UI:
    def event(self, *a, **k):
        pass


def _agent(tmp_path, monkeypatch):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path / "home"))
    a = Agent(load_config(str(tmp_path / "none.yaml")), UI(), cwd=str(tmp_path))
    sent = []

    async def stream(messages, tools, **kw):
        sent.append([dict(m) for m in messages])
        return Turn(content="ok")
    a.llm.stream = stream
    a.llm.vision = False
    a.llm.probe_vision = lambda: asyncio.sleep(0, result=False)
    a.save = lambda: None
    return a, sent


def test_system_prompt_has_todays_date_last(tmp_path, monkeypatch):
    a, _ = _agent(tmp_path, monkeypatch)
    system = a.messages[0]["content"]
    today = dt.date.today().isoformat()
    assert DATE_RE.search(system).group(1) == today
    assert "go by this date, not by what you remember" in system
    # near the end: what is above it stays in llama-server's cache
    assert system.index("Today's date:") > len(system) * 0.6
    line = date_line(dt.datetime(2026, 11, 10, 8, 0).astimezone())
    assert line.startswith("Today's date: 2026-11-10 (Tuesday, November 10, 2026)")


def test_date_after_each_message(tmp_path, monkeypatch):
    """Next to what the model reads last, where it writes its searches; the chat shows only what you typed."""
    a, sent = _agent(tmp_path, monkeypatch)
    asyncio.run(a.run("Check the latest AI news"))
    user = sent[-1][-1]
    assert user["content"].startswith("Check the latest AI news\n\n(Today is " + dt.date.today().isoformat())
    assert a.messages[1]["_typed"] == "Check the latest AI news"
    from trismegistus.tui.app import user_text
    assert user_text(a.messages[1]) == "Check the latest AI news"


def test_day_change_adds_a_note_once(tmp_path, monkeypatch):
    """With agent.date_in_messages off: only once, when the day changes."""
    a, sent = _agent(tmp_path, monkeypatch)
    a.cfg["agent"]["date_in_messages"] = False
    asyncio.run(a.run("hello"))
    assert "(Today is" not in sent[-1][-1]["content"]                   # same day: nothing added

    real = dt.date
    tomorrow = real.today() + dt.timedelta(days=1)

    class Tomorrow(real):
        @classmethod
        def today(cls):
            return tomorrow
    monkeypatch.setattr(agent_mod.dt, "date", Tomorrow)
    asyncio.run(a.run("what year is it?"))
    user = sent[-1][-1]
    assert user["content"].startswith("what year is it?\n\n(Today is ")
    note = [m for m in a.messages if m.get("_date")]
    assert len(note) == 1 and note[0]["_typed"] == "what year is it?"
    assert note[0]["_date"] == tomorrow.isoformat()
    asyncio.run(a.run("and now?"))
    assert sent[-1][-1]["content"] == "and now?"                          # told once
    # the system prompt itself is not touched (llama-server keeps its cache)
    assert DATE_RE.search(a.messages[0]["content"]).group(1) == dt.datetime.now().date().isoformat()


def test_search_for_an_older_year_gets_a_note():
    from trismegistus.tools.web import stale_year_note
    today = dt.date(2026, 11, 10)
    note = stale_year_note("AI artificial intelligence news November 2025", today)
    assert note.startswith("Today is 2026-11-10. This query asks for 2025") and "with 2026" in note
    assert stale_year_note("cybersecurity news November 2026", today) == ""
    assert stale_year_note("history of the 2008 financial crisis", today) == ""   # an older year on purpose
    assert stale_year_note("latest Python release", today) == ""
    assert stale_year_note("CVE 2025 2026 latest", today) == ""
