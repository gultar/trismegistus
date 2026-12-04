"""web_search (DuckDuckGo HTML or SearXNG — no API keys) and web_extract (page → markdown-ish text)."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
import tempfile
import time
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx

from .base import Tool, ToolContext, error, ok, register, short, truncate_middle

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")


# ── search ────────────────────────────────────────────────────────────────
class _DDG(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results: list[dict] = []
        self._field = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "a" and "result__a" in cls:
            href = a.get("href") or ""
            if "uddg=" in href:
                href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
            self.results.append({"title": "", "url": href, "description": ""})
            self._field = "title"
        elif tag in ("a", "div") and "result__snippet" in cls and self.results:
            self._field = "description"

    def handle_endtag(self, tag):
        if tag in ("a", "div"):
            self._field = None

    def handle_data(self, data):
        if self._field and self.results:
            self.results[-1][self._field] += data


class SearchBlocked(Exception):
    """The engine answered with an anti-bot / rate-limit page instead of results (not 'no results')."""


# DuckDuckGo serves its anti-bot challenge as HTTP 202 (or 403/429); the body carries these.
_BLOCK_MARKERS = ("anomaly", "challenge-platform", "unusual traffic", "detected unusual", "are you a robot")


def _ddg_once(query: str, limit: int) -> list[dict]:
    r = httpx.post("https://html.duckduckgo.com/html/", data={"q": query}, headers={"User-Agent": UA},
                   timeout=20, follow_redirects=True)
    if r.status_code in (202, 403, 429):   # 202 is DDG's anomaly page; raise_for_status lets 2xx pass
        raise SearchBlocked(f"DuckDuckGo returned HTTP {r.status_code} (anti-bot / rate-limit page)")
    r.raise_for_status()
    p = _DDG()
    p.feed(r.text)
    out = [{k: " ".join(v.split()) for k, v in res.items()} for res in p.results
           if res["url"].startswith("http") and "duckduckgo.com/y.js" not in res["url"]]
    if not out and any(m in r.text.lower() for m in _BLOCK_MARKERS):
        raise SearchBlocked("DuckDuckGo returned a challenge page with no results")
    return out[:limit]


def _ddg(query: str, limit: int, attempts: int = 2) -> list[dict]:
    """One retry after a short wait: DDG blocks are often per-request and clear on their own."""
    last: SearchBlocked | None = None
    for i in range(attempts):
        try:
            return _ddg_once(query, limit)
        except SearchBlocked as exc:
            last = exc
            if i + 1 < attempts:
                time.sleep(1.5)
    raise last if last else SearchBlocked("DuckDuckGo search blocked")


class _SearxHTML(HTMLParser):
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


def _run_backend(name: str, query: str, limit: int, ctx: ToolContext) -> list[dict]:
    if name == "searxng":
        return _searxng(str(ctx.cfg.get_path("web.searxng_url") or ""), query, limit)
    return _ddg(query, limit)


def web_search(args: dict, ctx: ToolContext) -> str:
    query = (args.get("query") or "").strip()
    if not query:
        return error("web_search: missing 'query'.")
    limit = max(1, min(int(args.get("limit") or 5), 20))
    backend = ctx.cfg.get_path("web.search_backend", "duckduckgo")
    searxng_url = str(ctx.cfg.get_path("web.searxng_url") or "").strip()
    # The configured backend first. When DuckDuckGo is blocked and a SearXNG URL is set, try it too.
    chain = ["searxng"] if backend == "searxng" else ["duckduckgo"]
    if chain[0] == "duckduckgo" and searxng_url:
        chain.append("searxng")

    blocked: Exception | None = None
    for i, name in enumerate(chain):
        try:
            results = _run_backend(name, query, limit, ctx)
        except SearchBlocked as exc:
            blocked = exc
            continue                       # engine is rate-limiting: try the next one
        except httpx.HTTPError as exc:
            if i == 0:
                return error(f"Search failed ({name}): {exc}")
            continue                       # a fallback that won't connect (e.g. no SearXNG there): ignore it
        stale = stale_year_note(query)
        extra = {"date_note": stale} if stale else {}
        if not results:
            return ok(query=query, backend=name, results=[], **extra,
                      note="No results. Try different or broader terms.")
        return ok(query=query, backend=name, results=results, **extra)

    # Every backend we tried is blocking us.
    hint = ("The engine is rate-limiting automated searches, so this is NOT 'no results found'. Wait a few "
            "minutes and avoid firing many searches at once.")
    if backend != "searxng" and not searxng_url:
        hint += " Or run a keyless SearXNG and set web.searxng_url + web.search_backend=searxng."
    elif backend != "searxng":
        hint += f" A SearXNG fallback at {searxng_url} was tried but did not answer."
    return error(f"Search blocked: {blocked}. {hint}")


_YEAR = re.compile(r"\b(19\d\d|20\d\d)\b")
_NOW_WORDS = re.compile(r"\b(latest|news|current|currently|recent|recently|new|newest|today|this (?:week|month|year)|"
                        r"upcoming|now|january|february|march|april|may|june|july|august|september|october|"
                        r"november|december)\b", re.I)


def stale_year_note(query: str, today: dt.date | None = None) -> str:
    """A search for "latest … 2025" when it is 2026: say so (the query is not changed; an older
    year can be what was meant)."""
    today = today or dt.date.today()
    years = {int(y) for y in _YEAR.findall(query)}
    old = sorted(y for y in years if y < today.year)
    if not old or today.year in years or not _NOW_WORDS.search(query):
        return ""
    return (f"Today is {today.isoformat()}. This query asks for {old[-1]}: if you want current "
            f"information, search again with {today.year}.")


# ── extract ───────────────────────────────────────────────────────────────
class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "aside", "iframe", "template"}
    BLOCK = {"p", "div", "section", "article", "main", "br", "tr", "table", "ul", "ol", "blockquote", "figure"}

    def __init__(self, base: str):
        super().__init__()
        self.base, self.out, self.skip, self.pre, self.href = base, [], 0, 0, None
        self.title, self._in_title = "", False
        self.links: list[tuple[str, str, bool]] = []   # (text, url, in navigation/header/footer)
        self.rel: dict[str, str] = {}                   # rel=next / rel=prev
        self._link: list | None = None
        self.scripts = 0

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def _collect(self, tag, a):
        if tag == "script":
            self.scripts += 1
        rel = (a.get("rel") or "").lower()
        if tag in ("a", "link") and a.get("href") and not a["href"].startswith(("#", "javascript:", "mailto:")):
            url = urljoin(self.base, a["href"]).split("#")[0]
            for r in ("next", "prev", "previous"):
                if r in rel.split():
                    self.rel.setdefault("prev" if r == "previous" else r, url)
            if tag == "a":
                self._link = [url, [], self.skip > 0]

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self._collect(tag, a)
        if tag in self.SKIP:
            self.skip += 1
        if self.skip:
            return
        if tag == "title":
            self._in_title = True
        elif re.fullmatch(r"h[1-6]", tag):
            self.out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag == "pre":
            self.pre += 1
            self.out.append("\n```\n")
        elif tag == "code" and not self.pre:
            self.out.append("`")
        elif tag == "a" and a.get("href") and not a["href"].startswith(("#", "javascript:")):
            self.href = urljoin(self.base, a["href"])
            self.out.append("[")
        elif tag == "img" and a.get("alt"):
            self.out.append(f"[IMAGE: {a['alt']}]")
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag == "a" and self._link is not None:
            url, words, nav = self._link
            self.links.append((" ".join("".join(words).split())[:120], url, nav))
            self._link = None
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "title":
            self._in_title = False
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self.out.append("\n```\n")
        elif tag == "code" and not self.pre:
            self.out.append("`")
        elif tag == "a" and self.href:
            self.out.append(f"]({self.href})")
            self.href = None
        elif tag in self.BLOCK or re.fullmatch(r"h[1-6]", tag):
            self.out.append("\n")

    def handle_data(self, data):
        if self._link is not None:
            self._link[1].append(data)
        if self._in_title:
            self.title += data
            return
        if self.skip:
            return
        self.out.append(data if self.pre else re.sub(r"\s+", " ", data))

    def text(self) -> str:
        t = unescape("".join(self.out))
        t = re.sub(r"[ \t]+\n", "\n", t)
        t = re.sub(r"\n{3,}", "\n\n", t)
        return t.strip()


NEXT = re.compile(r"^\s*(next|suivant|siguiente|continue|weiter|forward)\b|(→|»|›)\s*$", re.I)
PREV = re.compile(r"^\s*(prev|previous|précédent|precedent|anterior|back|zurück)\b|^\s*(←|«|‹)", re.I)


def lightpanda(cfg) -> str | None:
    """The Lightpanda binary: web.lightpanda (a path), else Trismegistus's own venv, else PATH."""
    import sys
    from pathlib import Path
    setting = str(cfg.get_path("web.lightpanda", "auto") or "auto")
    if setting in ("off", "none", "false"):
        return None
    if setting != "auto":
        return setting if Path(setting).expanduser().is_file() else None
    beside = Path(sys.executable).parent / ("lightpanda.exe" if sys.platform == "win32" else "lightpanda")
    return str(beside) if beside.is_file() else shutil.which("lightpanda")


def _render(url: str, cfg=None) -> tuple[str, str] | None:
    """(the page's HTML after its JavaScript ran, which browser ran it). Lightpanda first — a headless
    browser made for this: ~30 MB and a fraction of a second, where Chromium takes hundreds of MB
    (which can push parts of the model out of RAM) — then Chromium with a throwaway profile."""
    import os
    from .vision import _browsers, _run
    lp = lightpanda(cfg) if cfg is not None else None
    if lp:
        r = _run([lp, "fetch", "--dump", "html", "--strip-mode", "js", "--strip-mode", "css",
                  "--wait-until", "networkalmostidle", "--wait-ms", "8000", "--terminate-ms", "15000",
                  "--log-level", "error", url], 30)
        if r.returncode == 0 and "<" in (r.stdout or "") and len(r.stdout) > 200:
            return r.stdout, "Lightpanda"
    root = ["--no-sandbox"] if hasattr(os, "geteuid") and os.geteuid() == 0 else []
    for exe, path in _browsers():
        with tempfile.TemporaryDirectory() as prof:
            head = [] if exe == "chrome-headless-shell" else ["--headless=new", "--no-first-run"]
            r = _run([path, *head, "--disable-gpu", *root, f"--user-data-dir={prof}", "--virtual-time-budget=6000",
                      "--dump-dom", url], 45)
        if r.returncode == 0 and "<" in (r.stdout or ""):
            return r.stdout, exe
    return None


def _links(p: "_Text", page_url: str, mode: str) -> dict:
    """next / previous page, plus the page's links: 'nav' = the navigation links (menus, sidebars,
    footers: where tutorials keep their chapter list); 'all' = every link, same site first."""
    out: dict = {}
    nxt = p.rel.get("next") or next((u for t, u, _ in p.links if t and NEXT.search(t) and u != page_url), None)
    prv = p.rel.get("prev") or next((u for t, u, _ in p.links if t and PREV.search(t) and u != page_url), None)
    if nxt:
        out["next"] = nxt
    if prv:
        out["previous"] = prv
    if mode in ("nav", "all"):
        host = urlparse(page_url).netloc
        seen, rows = set(), []
        for text, url, nav in p.links:
            if url in seen or url == page_url or not url.startswith("http") or (mode == "nav" and not nav):
                continue
            seen.add(url)
            rows.append((urlparse(url).netloc != host, f"{text or '(no text)'} — {url}"))
        rows = [r for _, r in sorted(rows, key=lambda x: x[0])]  # stable: same site first, page order kept
        cap = 30 if mode == "nav" else 200
        if rows:
            out["links" if mode == "all" else "navigation"] = rows[:cap] + ([f"… {len(rows) - cap} more"] if len(rows) > cap else [])
    return out


def _extract_one(url: str, ctx: ToolContext, limit: int, links: str = "nav", render: str = "auto",
                 links_only: bool = False) -> dict:
    try:
        r = httpx.get(url, headers={"User-Agent": UA}, timeout=30, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError as exc:
        if render == "never":
            return {"url": url, "error": str(exc)}
        got = _render(url, ctx.cfg)  # some sites refuse plain HTTP clients but serve a browser
        if got is None:
            return {"url": url, "error": str(exc)}
        return _from_html(got[0], url, ctx, limit, links, links_only, rendered=got[1])
    ctype = r.headers.get("content-type", "")
    if "pdf" in ctype or url.lower().endswith(".pdf"):
        if not shutil.which("pdftotext"):
            return {"url": url, "error": "PDF needs pdftotext (pacman -S poppler)."}
        with tempfile.NamedTemporaryFile(suffix=".pdf") as fh:
            fh.write(r.content)
            fh.flush()
            text = subprocess.run(["pdftotext", "-layout", fh.name, "-"], capture_output=True).stdout.decode(errors="replace")
        title = url
    elif "html" in ctype or "<html" in r.text[:500].lower():
        if render == "always":
            got = _render(str(r.url), ctx.cfg)
            if got:
                return _from_html(got[0], str(r.url), ctx, limit, links, links_only, rendered=got[1])
        res = _from_html(r.text, str(r.url), ctx, limit, links, links_only)
        # Next to nothing but scripts: the page is built by JavaScript. Run it in a headless browser.
        if render == "auto" and res.pop("_thin", False):
            got = _render(str(r.url), ctx.cfg)
            if got:
                rendered = _from_html(got[0], str(r.url), ctx, limit, links, links_only, rendered=got[1])
                if len(rendered.get("content") or "") > len(res.get("content") or ""):
                    return rendered
        res.pop("_thin", None)
        return res
    else:
        text, title = r.text, url
    shown, more = _page_window(text, limit, ctx)
    return {"url": str(r.url), "title": title, "content": shown, **more}


def _from_html(html: str, url: str, ctx: ToolContext, limit: int, links: str, links_only: bool,
               rendered: str = "") -> dict:
    p = _Text(url)
    p.feed(html)
    text, title = p.text(), " ".join(p.title.split())
    if links_only:
        res = {"url": url, "title": title, **_links(p, url, "all")}
        res.pop("_thin", None)
        return res
    shown, more = _page_window(text, limit, ctx)
    res = {"url": url, "title": title, "content": shown, **more, **_links(p, url, links)}
    if rendered:
        res["rendered"] = f"JavaScript ran in a headless browser ({rendered})"
    elif len(text) < 400 and p.scripts >= 3:
        res["_thin"] = True
    return res


def _page_window(text: str, limit: int, ctx: ToolContext) -> tuple[str, dict]:
    """A page longer than the budget: its beginning (cut at a paragraph), and the whole text in a
    file the model continues reading with read_file from the given line."""
    if len(text) <= limit:
        return text, {}
    import time
    cut = text.rfind("\n\n", int(limit * 0.8), limit)
    cut = cut if cut > 0 else limit
    d = ctx.home / "scratch" / ctx.session_id / "web"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"page-{int(time.time() * 1000)}.txt"
    path.write_text(text, encoding="utf-8", errors="replace")
    line = text.count("\n", 0, cut) + 2  # the first line not shown
    return text[:cut], {"full_text_file": str(path), "total_chars": len(text), "shown_chars": cut,
                        "continue": f"read_file {path} with offset={line} for the rest ({len(text) - cut:,} more characters)"}


def _url_items(urls) -> list[tuple[str, dict]]:
    """'urls' as the model wrote it: a URL, a list of URLs, or objects like {"url": …, "links_only": true}
    (their own options apply to that URL)."""
    if isinstance(urls, (str, dict)):
        urls = [urls]
    out = []
    for item in urls if isinstance(urls, list) else []:
        if isinstance(item, str) and item.strip():
            out.append((item.strip(), {}))
        elif isinstance(item, dict):
            url = item.get("url") or item.get("href") or item.get("link")
            if isinstance(url, str) and url.strip():
                out.append((url.strip(), {k: v for k, v in item.items() if k in ("links_only", "links", "render", "char_limit")}))
    return out


def _urls_label(a: dict) -> str:
    return short(", ".join(u for u, _ in _url_items(a.get("urls"))), 90)


def web_extract(args: dict, ctx: ToolContext) -> str:
    items = _url_items(args.get("urls"))
    if not items:
        return error("web_extract: give 'urls', a list of up to 5 URLs as strings, e.g. "
                     "{\"urls\": [\"https://example.com\"], \"links_only\": true}.")
    items = items[:5]
    urls = [u for u, _ in items]
    per_page = int(ctx.cfg.get_path("web.extract_chars", 40000))
    total = int(ctx.cfg.get_path("web.extract_total_chars", 60000))
    asked = int(args.get("char_limit") or 0)
    # one page gets the full budget; several share the call's total, so a 5-URL call can't flood the context
    limit = max(2000, min(asked or per_page, total // len(urls)))
    results = []
    for url, own in items:
        opt = {**args, **own}
        page_limit = max(2000, min(int(own["char_limit"]), total // len(urls))) if own.get("char_limit") else limit
        results.append(_extract_one(url, ctx, page_limit, links=str(opt.get("links") or "nav").lower(),
                                    render=str(opt.get("render") or "auto").lower(),
                                    links_only=bool(opt.get("links_only"))))
    return ok(results=results)


register(Tool(
    name="web_search", emoji="🌐", read_only=True,
    schema={"name": "web_search", "description": (
        "Search the web for information. Returns up to 5 results by default with titles, URLs, and descriptions. "
        "Operators such as site:domain and \"exact phrase\" usually work."), "parameters": {
        "type": "object", "properties": {
            "query": {"type": "string", "description": "The search query to look up on the web."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5, "description": "Maximum number of results (default 5)."},
        }, "required": ["query"]}},
    handler=web_search, label=lambda a: a.get("query", ""),
))

register(Tool(
    name="web_extract", emoji="📄", read_only=True,
    schema={"name": "web_extract", "description": (
        "Extract content from web page URLs. Returns clean page content in markdown/text (fast, no "
        "summarization). Also works with PDF URLs. Pages within the character budget return whole; a longer "
        "page returns its beginning plus the path of the full text and the read_file offset to continue from. "
        "Each page also gives 'next'/'previous' (the following/preceding page of a tutorial or docs) and its "
        "navigation links. links_only=true returns just the page's links, in order: use it on a tutorial's "
        "contents page, put the chapters in todo_list, then read and carry out one chapter at a time. Pages "
        "built by JavaScript are rendered in a headless browser automatically."), "parameters": {
        "type": "object", "properties": {
            "urls": {"type": "array", "items": {"type": "string"}, "maxItems": 5, "description": "URLs to extract (max 5 per call)"},
            "char_limit": {"type": "integer", "minimum": 2000, "description": "Per-page character budget (default: the user's setting, ~40000; several URLs share the call's total)."},
            "links_only": {"type": "boolean", "description": "Only the page's links (a site's or tutorial's table of contents), no content."},
            "links": {"type": "string", "enum": ["nav", "all", "none"], "description": "Links to list besides the content: nav (default: menus, sidebars, footers), all, none."},
            "render": {"type": "string", "enum": ["auto", "always", "never"], "description": "Run the page's JavaScript in a headless browser: auto (default: when the page is empty without it), always, never."},
        }, "required": ["urls"]}},
    handler=web_extract, label=_urls_label,
))
