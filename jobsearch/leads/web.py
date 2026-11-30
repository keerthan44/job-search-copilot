"""Web access for the leads: page fetches and SearXNG search, for the fixed steps and for
Qwen's tools (agent.py).

Guards: http(s) only, no localhost or private addresses (checked again on every redirect), no linkedin.com (LinkedIn is read only by
the extension, at the runner's pace), robots.txt respected, 1-2 s between requests to one host, a
size cap. Pages are cached in web_cache for CACHE_DAYS so a rerun or rescore doesn't fetch again."""

import ipaddress
import json
import logging
import random
import re
import socket
import threading
import time
import urllib.robotparser
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

from ..timeutil import now_utc

log = logging.getLogger(__name__)

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
MAX_BYTES = 512 * 1024
CACHE_DAYS = 14
BLOCKED_HOSTS = ("linkedin.com", "lnkd.in")


class SearchDown(ConnectionError):
    """SearXNG unreachable, or every engine it asked failed (e.g. DuckDuckGo's captcha). Callers that
    must not read "no results" as "nothing exists" pass strict=True and get this instead of []."""


class Blocked(Exception):
    """A URL the guards refuse."""


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _bad_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Loopback, private, link-local (169.254.169.254, the cloud metadata address), multicast, reserved,
    unspecified, or otherwise not on the public internet (100.64/10 shared space, ...)."""
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if inner is not None and _bad_ip(inner):
            return True
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def blocked_reason(url: str) -> str | None:
    """Why the guards refuse `url`, or None. The host is resolved and every address it has is checked,
    so a public name pointing at 127.0.0.1 is refused too. Called again on every redirect (guarded_send)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return "only http(s) URLs"
    host = (p.hostname or "").lower().rstrip(".")
    if not host:
        return "no host"
    if any(host == b or host.endswith("." + b) for b in BLOCKED_HOSTS):
        return "LinkedIn is read only by the extension"
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return "local address"
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return None  # let the fetch fail on its own
    for a in addrs:
        try:
            ip = ipaddress.ip_address(a.split("%")[0])
        except ValueError:
            return "unreadable address"
        if _bad_ip(ip):
            return "private address"
    return None


MAX_REDIRECTS = 5


def guarded_send(
    client: httpx.Client,
    method: str,
    url: str,
    check=blocked_reason,
    stream: bool = False,
    max_redirects: int = MAX_REDIRECTS,
    **kw,
) -> httpx.Response:
    """A request whose redirects are followed by hand: each hop's URL goes through `check`
    (blocked_reason) first, so a public page can't redirect us to 127.0.0.1:8765 or 169.254.169.254.
    Raises Blocked for a refused hop or too many redirects. With `stream` the body is not read: the
    caller closes the response."""
    req = client.build_request(method, url, **kw)
    for hop in range(max_redirects + 1):
        if check and (why := check(str(req.url))):
            raise Blocked(why if not hop else f"redirected to a refused URL: {why}")
        r = client.send(req, stream=True, follow_redirects=False)
        if r.next_request is None:
            if not stream:
                try:
                    r.read()
                finally:
                    r.close()
            return r
        r.close()
        req = r.next_request
    raise Blocked(f"more than {max_redirects} redirects")


class _Text(HTMLParser):
    """Readable text and links from HTML, with no extra packages."""

    SKIP = {"script", "style", "noscript", "svg", "template", "head"}
    BLOCK = {
        "p",
        "div",
        "br",
        "li",
        "ul",
        "ol",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "section",
        "article",
        "header",
        "footer",
        "nav",
        "table",
        "blockquote",
        "pre",
        "dd",
        "dt",
        "main",
        "aside",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.links, self._skip, self._a = [], [], 0, None

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag == "a":
            href = dict(attrs).get("href")
            self._a = [href, []] if href else None
        if tag == "title" and not self._skip:
            self.out.append("\n")

    INLINE_GAP = {"a", "button", "label", "option", "td", "th", "img", "input"}

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag in self.INLINE_GAP and not self._skip:
            self.out.append(" ")  # "Conditions</a>hello@" must not read as one word
        if tag == "a" and self._a:
            self.links.append((" ".join("".join(self._a[1]).split()), self._a[0]))
            self._a = None
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        self.out.append(data)
        if self._a is not None:
            self._a[1].append(data)


def html_to_text(html: str, base: str = "") -> tuple[str, list[tuple[str, str]]]:
    """(text, [(link text, absolute href)])."""
    p = _Text()
    try:
        p.feed(html)
        p.close()
    except Exception:  # broken markup: keep what was read
        pass
    lines = [" ".join(l.split()) for l in "".join(p.out).splitlines()]
    text = "\n".join(l for l in lines if l)
    links = []
    for t, href in p.links:
        href = href.strip()
        if href.startswith(("mailto:", "tel:")):
            links.append((t, href))
        elif not href.startswith(("javascript:", "#")):
            links.append((t, urljoin(base, href)))
    return text, links


class Web:
    """Fetches pages (cached in web_cache) and searches SearXNG."""

    def __init__(
        self,
        conn,
        searxng_url: str | None = "http://127.0.0.1:8888",
        gap: tuple[float, float] = (1.0, 2.0),
        client: httpx.Client | None = None,
        check_robots: bool = True,
        check_hosts: bool = True,
        search_gap: tuple[float, float] = (3.0, 6.0),
    ):
        self.conn, self.searxng_url, self.gap = conn, (searxng_url or "").rstrip("/"), gap
        self.search_gap = search_gap  # Back-to-back searches got DuckDuckGo and Brave to block us
        # follow_redirects stays on for other users of this client (github.py, a fixed API host); every
        # fetch here goes through guarded_send, which follows redirects itself and checks each one.
        self.client = client or httpx.Client(
            headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=20, follow_redirects=True
        )
        self.check_robots, self.check_hosts = check_robots, check_hosts
        self._last: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._lock = threading.Lock()

    # --- pacing and robots ---------------------------------------------------------------
    def _wait(self, host: str, gap: tuple[float, float] | None = None) -> None:
        with self._lock:
            last = self._last.get(host, 0.0)
            due = last + random.uniform(*(gap or self.gap))
            pause = max(0.0, due - time.time())
            self._last[host] = time.time() + pause
        if pause:
            time.sleep(pause)

    def _allowed(self, url: str) -> bool:
        if not self.check_robots:
            return True
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        if root not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = guarded_send(
                    self.client,
                    "GET",
                    root + "/robots.txt",
                    check=blocked_reason if self.check_hosts else None,
                    timeout=10,
                )
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except Exception:
                rp.parse([])
            self._robots[root] = rp
        rp = self._robots[root]
        return rp is None or rp.can_fetch(UA, url)

    # --- cache ---------------------------------------------------------------------------
    def cached(self, url: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM web_cache WHERE url = ?", (url,)).fetchone()
        if not row:
            return None
        if datetime.fromisoformat(row["fetched_at"]) < datetime.now(UTC) - timedelta(
            days=CACHE_DAYS
        ):
            return None
        return {
            "url": url,
            "status": row["status"],
            "text": row["text"] or "",
            "links": json.loads(row["links"] or "[]"),
        }

    def _store(self, url: str, status: int, text: str, links: list) -> None:
        self.conn.execute(
            "INSERT INTO web_cache(url, status, text, links, fetched_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(url) DO UPDATE SET status=excluded.status, text=excluded.text, links=excluded.links, "
            "fetched_at=excluded.fetched_at",
            (url, status, text, json.dumps(links), now_utc()),
        )

    def prune(self) -> int:
        cut = (datetime.now(UTC) - timedelta(days=CACHE_DAYS)).isoformat(timespec="seconds")
        return self.conn.execute("DELETE FROM web_cache WHERE fetched_at < ?", (cut,)).rowcount

    # --- fetching ------------------------------------------------------------------------
    def raw(
        self, url: str, accept_json: bool = False, headers: dict | None = None
    ) -> httpx.Response:
        """A guarded GET without the cache (JSON APIs, the source's pages). `headers` are added to the
        request (the SEC's declared User-Agent)."""
        if self.check_hosts and (why := blocked_reason(url)):
            raise Blocked(why)
        self._wait(host_of(url))
        h = {"Accept": "application/json"} if accept_json else {}
        return guarded_send(
            self.client,
            "GET",
            url,
            check=blocked_reason if self.check_hosts else None,
            headers={**h, **(headers or {})},
        )

    def page(self, url: str, use_cache: bool = True) -> dict:
        """{url, status, text, links}. Raises Blocked for a refused URL; a failed fetch is status 0."""
        if self.check_hosts and (why := blocked_reason(url)):
            raise Blocked(why)
        if use_cache and (hit := self.cached(url)):
            return hit
        if not self._allowed(url):
            raise Blocked("robots.txt disallows it")
        self._wait(host_of(url))
        try:
            r = guarded_send(
                self.client,
                "GET",
                url,
                check=blocked_reason if self.check_hosts else None,
                stream=True,
            )
            try:
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) >= MAX_BYTES:
                        break
                status, final, ctype = r.status_code, str(r.url), r.headers.get("content-type", "")
            finally:
                r.close()
        except Exception as e:  # a redirect to a refused URL (Blocked) is a failed fetch too
            log.info("fetch failed %s: %s", url, e)
            return {"url": url, "status": 0, "text": "", "links": []}
        html = body.decode("utf-8", "replace")
        if "html" in ctype or html.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
            text, links = html_to_text(html, final)
        else:
            text, links = html[:200_000], []
        self._store(url, status, text, links)
        return {"url": url, "status": status, "text": text, "links": links}

    # --- search --------------------------------------------------------------------------
    def search(self, query: str, n: int = 8, strict: bool = False) -> list[dict]:
        """[{title, url, snippet}] from the local SearXNG. [] when it's down (logged), or SearchDown with
        strict=True. No results while engines failed (captcha, timeout) counts as down."""
        if not self.searxng_url:
            if strict:
                raise SearchDown("no SearXNG configured")
            return []
        self._wait(" search", self.search_gap)  # not a real host: one shared pace for all searches
        try:
            r = self.client.get(
                f"{self.searxng_url}/search", params={"q": query, "format": "json"}, timeout=30
            )
            r.raise_for_status()
            body = r.json()
            results = body.get("results", [])
            if not results and body.get("unresponsive_engines"):
                raise SearchDown(f"engines failed: {body['unresponsive_engines']}")
        except Exception as e:
            log.warning(
                "SearXNG search failed (%s): %s. Is it running? docker compose -f deploy/searxng/docker-compose.yml up -d",
                query,
                e,
            )
            if strict:
                raise e if isinstance(e, SearchDown) else SearchDown(str(e)) from e
            return []
        out = []
        for res in results:
            url = res.get("url") or ""
            if not url or not host_of(url) or any(host_of(url).endswith(b) for b in BLOCKED_HOSTS):
                continue
            out.append(
                {
                    "title": res.get("title", ""),
                    "url": url,
                    "snippet": (res.get("content") or "")[:300],
                }
            )
            if len(out) >= n:
                break
        return out


def clip(text: str, limit: int = 6000) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[... cut]"


EMAIL = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}(?![\w-])"
)
