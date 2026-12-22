"""agent.compact_at sets the largest prompt; the rest of the context is the room for each reply.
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
