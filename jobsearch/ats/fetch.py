"""Many ATS API reads at once. Web.raw keeps 1-2 s between requests to a host, which is
right for company sites but would take hours for thousands of boards on four API hosts. Here each
host gets up to `per_host` requests at a time; a 429 or 5xx halves that host's limit (down to 1)
and the request is retried after a backoff. Guards are the same as the leads' web (blocked_reason), on
the first URL and on every redirect (guarded_send: redirects are followed by hand, never by httpx)."""

import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx

from ..leads.web import UA, Blocked, blocked_reason, guarded_send

log = logging.getLogger(__name__)


class Fetcher:
    def __init__(
        self,
        per_host: int = 8,
        workers: int = 32,
        timeout: float = 30,
        retries: int = 3,
        client=None,
        max_bytes: int = 8 * 1024 * 1024,
        deadline: float = 90,
        text_types: tuple | None = None,
    ):
        """as_text reads stop at max_bytes, and a read that runs past `deadline` seconds is dropped (status 0),
        so a huge page or a slow-drip server can't hold a worker. text_types: content types a text
        read accepts (substrings, e.g. ("html",)); another type answers (415, None). None: any."""
        self.per_host, self.workers, self.retries = per_host, workers, retries
        self.max_bytes, self.deadline, self.text_types = max_bytes, deadline, text_types
        self.client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": UA, "Accept": "application/json"},
        )
        self._lock = threading.Lock()
        self._limits: dict[str, int] = {}
        self._busy: dict[str, int] = {}
        self._checked: dict[str, str | None] = {}
        self._cv = threading.Condition(self._lock)

    def _acquire(self, host: str) -> None:
        with self._cv:
            while self._busy.get(host, 0) >= self._limits.setdefault(host, self.per_host):
                self._cv.wait()
            self._busy[host] = self._busy.get(host, 0) + 1

    def _release(self, host: str) -> None:
        with self._cv:
            self._busy[host] -= 1
            self._cv.notify_all()

    def _slow_down(self, host: str) -> None:
        with self._cv:
            self._limits[host] = max(1, self._limits.get(host, self.per_host) // 2)

    def _check(self, url: str) -> str | None:
        """blocked_reason, remembered per scheme and host for this run: thousands of boards sit on four API
        hosts, so each is resolved once. Every redirect hop goes through here too."""
        p = urlparse(url)
        key = f"{p.scheme}://{(p.hostname or '').lower()}"
        if key not in self._checked:
            self._checked[key] = blocked_reason(url)
        return self._checked[key]

    def close(self) -> None:
        self.client.close()

    def _text(self, url: str, check=None) -> tuple[int, object, str]:
        """A streamed text read, capped in bytes and wall-clock time: (status, text, URL after redirects)."""
        start = time.monotonic()
        r = guarded_send(self.client, "GET", url, check=self._hop_check(check), stream=True)
        final = str(r.url)
        try:
            if r.status_code != 200:
                return r.status_code, None, final
            ctype = r.headers.get("content-type", "").lower()
            if self.text_types and not any(t in ctype for t in self.text_types):
                return 415, None, final
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) >= self.max_bytes:
                    break
                if time.monotonic() - start > self.deadline:
                    log.info("%s: slower than %ss, dropped", url, self.deadline)
                    return 408, None, final  # not retried: the server is slow, not down
            return 200, body[: self.max_bytes].decode(r.encoding or "utf-8", "replace"), final
        finally:
            r.close()

    def _hop_check(self, check):
        """The guards on every redirect hop, then the caller's own check (careers.py: robots.txt, pacing)."""
        return self._check if check is None else (lambda u: self._check(u) or check(u))

    def get(self, url: str, as_text: bool = False, check=None, with_url: bool = False) -> tuple:
        """(status, parsed JSON or None). Status 0: the request failed or was refused by the guards.
        as_text (for RSS/HTML feeds): the body as a str instead of JSON, streamed and capped
        (408: past the deadline; 415: a content type not in text_types).
        For careers.py (as_text only): check(hop_url) → a refusal reason or None runs on every
        redirect hop after the guards; with_url adds the URL after redirects: (status, text, final_url)."""
        if with_url:
            final = [url]
            status, text = self._get(url, as_text, check, final)
            return status, text, final[0]
        return self._get(url, as_text, check, None)

    def _get(self, url: str, as_text: bool, check, final: list | None) -> tuple[int, object]:
        host = (urlparse(url).hostname or "").lower()
        if self._check(url):
            return 0, None
        for attempt in range(self.retries + 1):
            self._acquire(host)
            try:
                if as_text:
                    status, text, last = self._text(url, check)
                    if final is not None:
                        final[0] = last
                    if status == 200:
                        return 200, text
                else:
                    r = guarded_send(self.client, "GET", url, check=self._hop_check(check))
            except Blocked as e:
                log.info("%s: refused (%s)", url, e)
                return 0, None
            except httpx.HTTPError as e:
                log.debug("%s: %s", url, e)
                status = 0
            else:
                status = status if as_text else r.status_code
                if status == 200:
                    try:
                        return 200, r.json()
                    except ValueError:
                        return 200, None
            finally:
                self._release(host)
            if status in (429, 500, 502, 503, 504, 0) and attempt < self.retries:
                if status == 429:
                    self._slow_down(host)
                time.sleep((2**attempt) * random.uniform(1.0, 2.0))
                continue
            return status, None
        return 0, None

    def location(self, url: str) -> str | None:
        """Where a short link (grnh.se) redirects, read from one response's Location header; the target
        itself is not requested. None when the URL is refused, fails or doesn't redirect."""
        if self._check(url):
            return None
        host = (urlparse(url).hostname or "").lower()
        self._acquire(host)
        try:
            r = self.client.send(
                self.client.build_request("GET", url), stream=True, follow_redirects=False
            )
            r.close()
        except httpx.HTTPError as e:
            log.debug("%s: %s", url, e)
            return None
        finally:
            self._release(host)
        return str(r.next_request.url) if r.is_redirect and r.next_request is not None else None

    def get_many(self, urls: list[str], as_text: bool = False) -> list[tuple[int, object]]:
        """Results in the same order as urls."""
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return list(pool.map(lambda u: self.get(u, as_text=as_text), urls))
