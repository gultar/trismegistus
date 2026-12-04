"""Update web_search's SearXNG part in trismegistus/tools/web.py; the rest of the file stays as it is.

- JSON when SearXNG allows it; its normal result page when JSON gives 403 (format not enabled).
- SearXNG not running on this computer: started from its folder (default ~/Applications/searxng,
  or $TRISMEGISTUS_SEARXNG_DIR) with the first Python that has its packages (.venv, venv, env,
  local/py3 as SearXNG's own scripts make it, then the system python3); log in
  ~/.trismegistus/logs/searxng.log.
- Still no SearXNG: DuckDuckGo, and if that fails too, an error that names both reasons.
Usage: python searxng_fallback.py /path/to/trismegistus/tools/web.py   (safe to run again)"""
import ast
import py_compile
import re
import shutil
import sys
from pathlib import Path

NAMES = {"_SearxHTML", "_searxng_page", "_searxng_start", "_searxng"}

NEW = '''class _SearxHTML(HTMLParser):
    """Results of SearXNG's own result page: <article class="result ..."><h3><a href>title</a></h3>
    ... <p class="content">snippet</p>."""

    def __init__(self):
        super().__init__()
        self.results: list[dict] = []
        self._in_result = self._in_h3 = False
        self._field = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "article" and "result" in cls:
            self._in_result = True
            self.results.append({"title": "", "url": "", "description": ""})
        elif not self._in_result:
            return
        elif tag == "h3":
            self._in_h3 = True
        elif tag == "a" and self._in_h3 and not self.results[-1]["url"]:
            self.results[-1]["url"] = a.get("href") or ""
            self._field = "title"
        elif tag == "p" and "content" in cls and "empty_element" not in cls:
            self._field = "description"

    def handle_endtag(self, tag):
        if tag == "article":
            self._in_result = self._in_h3 = False
            self._field = None
        elif tag == "h3":
            self._in_h3 = False
            self._field = None
        elif tag in ("a", "p"):
            self._field = None

    def handle_data(self, data):
        if self._field and self.results:
            self.results[-1][self._field] += data


def _searxng_page(base: str, query: str, limit: int) -> list[dict]:
    url = base.rstrip("/") + "/search"
    headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"}
    r = httpx.get(url, params={"q": query, "format": "json"}, headers=headers, timeout=20, follow_redirects=True)
    if r.status_code != 403:
        r.raise_for_status()
        return [{"title": x.get("title", ""), "url": x.get("url", ""),
                 "description": short(x.get("content", ""), 300)}
                for x in r.json().get("results", [])[:limit]]
    # 403: the JSON format is not enabled in SearXNG's settings.yml (search.formats): read its result page
    r = httpx.get(url, params={"q": query}, headers={**headers, "Accept": "text/html"}, timeout=20,
                  follow_redirects=True)
    r.raise_for_status()
    p = _SearxHTML()
    p.feed(r.text)
    return [{"title": " ".join(x["title"].split()), "url": x["url"],
             "description": short(" ".join(x["description"].split()), 300)}
            for x in p.results if x["url"].startswith("http")][:limit]


def _searxng_start(base: str) -> str | None:
    """Start the local SearXNG (it keeps running afterwards). None once it answers, else why not."""
    import os
    import secrets
    import time
    from pathlib import Path
    from urllib.parse import urlparse

    u = urlparse(base)
    if (u.hostname or "") not in ("127.0.0.1", "localhost", "::1"):
        return f"SearXNG at {base} does not answer (not on this computer, so it is not started from here)"
    import shutil as _shutil
    folder = Path(os.environ.get("TRISMEGISTUS_SEARXNG_DIR") or Path.home() / "Applications" / "searxng").expanduser()
    if not (folder / "searx" / "webapp.py").is_file():
        return (f"SearXNG at {base} is not running, and it cannot be started: no SearXNG source folder at "
                f"{folder} (set TRISMEGISTUS_SEARXNG_DIR to it)")
    # the Python that has SearXNG's packages: its own virtualenvs (SearXNG's scripts make local/py3), then the system's
    rel = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    envs = [".venv", "venv", "env", ".env", "local/py3"]
    if (folder / "local").is_dir():
        envs += sorted(str(d.relative_to(folder)) for d in (folder / "local").glob("py*") if d.is_dir())
    candidates = [folder / e / rel for e in dict.fromkeys(envs)] + [Path(x) for x in
                  (_shutil.which("python3"), _shutil.which("python")) if x]
    py, tried = None, []
    for c in candidates:
        if not c.is_file():
            continue
        tried.append(str(c))
        ok_ = subprocess.run([str(c), "-c", "import flask, flask_babel, lxml, yaml"], cwd=str(folder),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode == 0
        if ok_:
            py = c
            break
    if py is None:
        return (f"SearXNG at {base} is not running, and it cannot be started: no Python with SearXNG's packages "
                f"(tried {', '.join(tried) or 'none found'}); install them with: cd {folder} && python3 -m venv .venv "
                f"&& .venv/bin/pip install -r requirements.txt")
    home = Path(os.environ.get("TRISMEGISTUS_HOME") or Path.home() / ".trismegistus").expanduser()
    (home / "logs").mkdir(parents=True, exist_ok=True)
    log = home / "logs" / "searxng.log"
    env = dict(os.environ, SEARXNG_SECRET=secrets.token_hex(32), SEARXNG_PORT=str(u.port or 8888),
               SEARXNG_BIND_ADDRESS=u.hostname or "127.0.0.1")
    with open(log, "ab") as out:
        proc = subprocess.Popen([str(py), "-m", "searx.webapp"], cwd=str(folder), env=env, stdout=out,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=(os.name != "nt"))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
            return f"SearXNG was started from {folder} but exited (code {proc.returncode}): " + " | ".join(tail)
        try:
            httpx.get(base, timeout=2)
            return None
        except httpx.HTTPError:
            time.sleep(0.5)
    return f"SearXNG was started from {folder} but did not answer within 60 s (log: {log})"


def _searxng(base: str, query: str, limit: int) -> list[dict]:
    """SearXNG (started first if it is local and not running); DuckDuckGo when it still fails."""
    base = base or "http://127.0.0.1:8888"
    try:
        return _searxng_page(base, query, limit)
    except httpx.ConnectError:
        problem = _searxng_start(base)
        if problem is None:
            try:
                return _searxng_page(base, query, limit)
            except (httpx.HTTPError, ValueError) as exc:
                problem = f"SearXNG was started but failed: {exc}"
    except (httpx.HTTPError, ValueError) as exc:
        problem = f"SearXNG at {base} failed: {exc}"
    try:
        return _ddg(query, limit)
    except Exception as exc:
        raise httpx.HTTPError(f"{problem}. DuckDuckGo, tried instead, failed too: {exc}") from exc
'''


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


def main(path: str) -> int:
    p = Path(path)
    src = p.read_text(encoding="utf-8")
    if NEW in src:
        print("already up to date:", p)
        tag_build(p.resolve().parents[2], "searxng-autostart")
        return 0
    tree = ast.parse(src)
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in NAMES]
    if not any(n.name == "_searxng" for n in nodes):
        print("ERROR: no top-level _searxng() in", p, "- nothing changed")
        return 1
    defined = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
            defined.add(n.name)
        elif isinstance(n, ast.Assign):
            defined |= {t.id for t in n.targets if isinstance(t, ast.Name)}
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            defined |= {(a.asname or a.name).split(".")[0] for a in n.names}
    missing = {"UA", "short", "httpx", "HTMLParser", "_ddg", "subprocess"} - defined
    if missing:
        print("ERROR: web.py lacks", ", ".join(sorted(missing)), "- nothing changed")
        return 1
    lines = src.splitlines(keepends=True)
    spans = sorted(((n.decorator_list[0].lineno if getattr(n, "decorator_list", None) else n.lineno) - 1,
                    n.end_lineno) for n in nodes)
    out, pos = [], 0
    for i, (a, b) in enumerate(spans):
        out.append("".join(lines[pos:a]))
        if i == 0:
            out.append(NEW)
        pos = b
        while pos < len(lines) and not lines[pos].strip():   # drop the blank lines the old block left
            pos += 1
        if i == 0 and pos < len(lines):
            out.append("\n\n")
    out.append("".join(lines[pos:]))
    backup = p.with_name(p.name + ".before-searxng-fallback")
    if not backup.exists():                                  # keep the very first original
        shutil.copy2(p, backup)
    old = src
    p.write_text("".join(out), encoding="utf-8")
    try:
        py_compile.compile(str(p), doraise=True)
    except py_compile.PyCompileError as exc:
        p.write_text(old, encoding="utf-8")
        print("ERROR: updated file did not compile, previous version restored:", exc)
        return 1
    print("updated:", p, "(original kept as", backup.name + ")")
    tag_build(p.resolve().parents[2], "searxng-autostart")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
