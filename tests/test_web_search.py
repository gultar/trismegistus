"""web_search survives DuckDuckGo's anti-bot block: it is detected (not a silent empty result),
retried, falls back to SearXNG when set, and otherwise returns a clear error the model can see."""
import json
import types

import httpx
import pytest

from trismegistus.config import load_config
from trismegistus.tools import web


class FakeResp:
    def __init__(self, status=200, text="", data=None):
        self.status_code, self.text, self._data = status, text, data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)

    def json(self):
        return self._data


def _ctx(tmp_path, **web_cfg):
    cfg = load_config(str(tmp_path / "none.yaml"))
    for k, v in web_cfg.items():
        cfg["web"][k] = v
    return types.SimpleNamespace(cfg=cfg)


DDG_OK = ('<a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fgithub.com%2Fggml-org%2Fllama.cpp">'
          'llama.cpp</a><a class="result__snippet">MoE offloading</a>')
DDG_BLOCK = "<html><body>Our systems have detected unusual traffic. challenge-platform anomaly</body></html>"


def test_ddg_parses_results(monkeypatch):
    monkeypatch.setattr(web.httpx, "post", lambda *a, **k: FakeResp(200, DDG_OK))
    out = web._ddg("llama.cpp", 5)
    assert out and out[0]["url"] == "https://github.com/ggml-org/llama.cpp"


def test_ddg_202_is_a_block_not_empty(monkeypatch):
    monkeypatch.setattr(web.httpx, "post", lambda *a, **k: FakeResp(202, DDG_BLOCK))
    monkeypatch.setattr(web.time, "sleep", lambda *_: None)
    with pytest.raises(web.SearchBlocked):
        web._ddg("anything", 5)


def test_ddg_200_challenge_body_is_a_block(monkeypatch):
    monkeypatch.setattr(web.httpx, "post", lambda *a, **k: FakeResp(200, DDG_BLOCK))
    monkeypatch.setattr(web.time, "sleep", lambda *_: None)
    with pytest.raises(web.SearchBlocked):
        web._ddg("anything", 5)


def test_blocked_ddg_falls_back_to_searxng(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, search_backend="duckduckgo", searxng_url="http://127.0.0.1:8888")
    monkeypatch.setattr(web, "_ddg", lambda *a, **k: (_ for _ in ()).throw(web.SearchBlocked("HTTP 202")))
    monkeypatch.setattr(web, "_searxng", lambda base, q, n: [{"title": "T", "url": "https://x", "description": "d"}])
    out = json.loads(web.web_search({"query": "q"}, ctx))
    assert not out.get("error") and out["backend"] == "searxng" and out["results"][0]["url"] == "https://x"


def test_blocked_ddg_without_searxng_returns_loud_error(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, search_backend="duckduckgo", searxng_url="")
    monkeypatch.setattr(web, "_ddg", lambda *a, **k: (_ for _ in ()).throw(web.SearchBlocked("HTTP 202 anti-bot")))
    out = json.loads(web.web_search({"query": "q"}, ctx))
    assert out["error"] and "rate-limiting" in out["error"] and "202" in out["error"]


def test_blocked_ddg_with_dead_searxng_still_reports_the_block(tmp_path, monkeypatch):
    # the default config ships searxng_url=127.0.0.1:8888; if nothing runs there the fallback must not
    # mask the real DuckDuckGo block with a connection error.
    ctx = _ctx(tmp_path, search_backend="duckduckgo", searxng_url="http://127.0.0.1:8888")
    monkeypatch.setattr(web, "_ddg", lambda *a, **k: (_ for _ in ()).throw(web.SearchBlocked("HTTP 202")))
    monkeypatch.setattr(web, "_searxng",
                        lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("connection refused")))
    out = json.loads(web.web_search({"query": "q"}, ctx))
    assert out["error"] and "Search blocked" in out["error"] and "did not answer" in out["error"]


def test_searxng_primary_connection_error_is_surfaced(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, search_backend="searxng", searxng_url="http://127.0.0.1:8888")
    monkeypatch.setattr(web, "_searxng",
                        lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("refused")))
    out = json.loads(web.web_search({"query": "q"}, ctx))
    assert out["error"] and "Search failed (searxng)" in out["error"]


def test_empty_results_render_the_note_not_blank():
    from trismegistus.tui.widgets import _result_preview
    blank = _result_preview("web_search", json.dumps({"results": [], "note": "No results. Try broader terms."}))
    assert blank == "No results. Try broader terms."
    hit = _result_preview("web_search", json.dumps({"results": [{"title": "T", "url": "https://x"}]}))
    assert "https://x" in hit
    err = _result_preview("web_search", json.dumps({"error": "Search blocked: HTTP 202. The engine is rate-limiting"}))
    assert err.startswith("✗") and "rate-limiting" in err
