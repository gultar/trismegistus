"""web_search with SearXNG: JSON when enabled, its HTML page when JSON gives 403, started when it is not
running, DuckDuckGo when it still cannot answer, and an error naming both reasons when that fails too."""
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from trismegistus.config import load_config
from trismegistus.tools import REGISTRY, web
from trismegistus.tools.base import ToolContext

PAGE = """<html><body><main id="results">
<article class="result result-default category-general">
  <a href="https://example.org/a" class="url_header">example.org › a</a>
  <h3><a href="https://example.org/a">First <span class="highlight">news</span> title</a></h3>
  <p class="content">Snippet about the <span>first</span> story.</p>
</article>
<article class="result result-default category-general">
  <h3><a href="https://example.com/b">Second title</a></h3>
  <p class="content empty_element">This site did not provide any description.</p>
</article>
<article class="result"><h3><a href="/relative">Not a web result</a></h3></article>
</main></body></html>"""


def _server(json_enabled: bool):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            if q.get("format") == ["json"]:
                if not json_enabled:
                    self.send_response(403)
                    self.end_headers()
                    return
                body = json.dumps({"results": [{"title": "J", "url": "https://j.example/x", "content": "jc"}]}).encode()
                ctype = "application/json"
            else:
                body, ctype = PAGE.encode(), "text/html"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _ctx(tmp_path, monkeypatch, url, searxng_dir=None):
    monkeypatch.setenv("TRISMEGISTUS_HOME", str(tmp_path))
    monkeypatch.setenv("TRISMEGISTUS_SEARXNG_DIR", str(searxng_dir or tmp_path / "no-searxng-here"))
    (tmp_path / "c.yaml").write_text(f"web:\n  search_backend: searxng\n  searxng_url: {url}\n")
    cfg = load_config(str(tmp_path / "c.yaml"))
    return ToolContext(cfg=cfg, home=tmp_path, cwd=str(tmp_path), session_id="s1")


def _search(ctx, q="news"):
    return json.loads(REGISTRY["web_search"].handler({"query": q}, ctx))


def test_json_when_enabled(tmp_path, monkeypatch):
    srv = _server(json_enabled=True)
    out = _search(_ctx(tmp_path, monkeypatch, f"http://127.0.0.1:{srv.server_port}"))
    assert out["results"] == [{"title": "J", "url": "https://j.example/x", "description": "jc"}]


def test_json_forbidden_reads_the_result_page(tmp_path, monkeypatch):
    srv = _server(json_enabled=False)
    out = _search(_ctx(tmp_path, monkeypatch, f"http://127.0.0.1:{srv.server_port}"))
    assert out["results"] == [
        {"title": "First news title", "url": "https://example.org/a", "description": "Snippet about the first story."},
        {"title": "Second title", "url": "https://example.com/b", "description": ""},
    ]


def test_not_running_is_started_from_its_folder(tmp_path, monkeypatch):
    # a fake SearXNG folder: searx/webapp.py serving the result page on SEARXNG_PORT, and a .venv python
    folder = tmp_path / "searxng"
    (folder / "searx").mkdir(parents=True)
    (folder / "searx" / "__init__.py").write_text("")
    (folder / "searx" / "webapp.py").write_text(
        "import os, http.server\n"
        f"PAGE = {PAGE!r}.encode()\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        if 'format=json' in self.path:\n"
        "            self.send_response(403); self.end_headers(); return\n"
        "        self.send_response(200); self.send_header('Content-Length', str(len(PAGE))); self.end_headers()\n"
        "        self.wfile.write(PAGE)\n"
        "http.server.ThreadingHTTPServer((os.environ['SEARXNG_BIND_ADDRESS'], int(os.environ['SEARXNG_PORT'])), H)"
        ".serve_forever()\n")
    for mod in ("flask", "flask_babel", "lxml", "yaml"):          # stand-ins for SearXNG's packages
        (folder / mod).mkdir()
        (folder / mod / "__init__.py").write_text("")
    # SearXNG's own scripts put its virtualenv in local/py3
    (folder / "local" / "py3" / "bin").mkdir(parents=True)
    (folder / "local" / "py3" / "bin" / "python").symlink_to(sys.executable)
    port = _free_port()
    monkeypatch.setattr(web, "_ddg", lambda q, n: (_ for _ in ()).throw(AssertionError("DuckDuckGo must not be used")))
    try:
        out = _search(_ctx(tmp_path, monkeypatch, f"http://127.0.0.1:{port}", folder))
        assert out["results"][0]["url"] == "https://example.org/a"
        assert (tmp_path / "logs" / "searxng.log").exists()
    finally:
        import subprocess
        subprocess.run(["pkill", "-f", f"{folder}"], check=False)


def test_cannot_start_falls_back_to_duckduckgo(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_ddg", lambda q, n: [{"title": "D", "url": "https://d.example", "description": "dd"}])
    out = _search(_ctx(tmp_path, monkeypatch, f"http://127.0.0.1:{_free_port()}"))
    assert out["results"][0]["url"] == "https://d.example"


def test_both_failing_names_both_reasons(tmp_path, monkeypatch):
    def blocked(q, n):
        raise RuntimeError("DuckDuckGo returned HTTP 202 (anti-bot)")
    monkeypatch.setattr(web, "_ddg", blocked)
    out = json.loads(REGISTRY["web_search"].handler({"query": "x"},
                                                    _ctx(tmp_path, monkeypatch, f"http://127.0.0.1:{_free_port()}")))
    text = json.dumps(out)
    assert "is not running, and it cannot be started" in text and "HTTP 202" in text


def test_folder_without_searxng_packages_says_how_to_install(tmp_path, monkeypatch):
    folder = tmp_path / "searxng"
    (folder / "searx").mkdir(parents=True)
    (folder / "searx" / "webapp.py").write_text("raise SystemExit(1)\n")
    (folder / "requirements.txt").write_text("")
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))        # no system python3 with the packages either
    def blocked(q, n):
        raise RuntimeError("DuckDuckGo returned HTTP 202 (anti-bot)")
    monkeypatch.setattr(web, "_ddg", blocked)
    out = json.loads(REGISTRY["web_search"].handler({"query": "x"}, _ctx(tmp_path, monkeypatch,
                     f"http://127.0.0.1:{_free_port()}", folder)))
    text = json.dumps(out)
    assert "no Python with SearXNG's packages" in text and "pip install -r requirements.txt" in text
