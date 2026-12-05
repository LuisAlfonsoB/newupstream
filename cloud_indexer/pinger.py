"""Website pinger: requests one or more URLs on a fixed schedule (default every 5 minutes).

Typical use: keep a free hosting service awake, or just know when a site goes down. Set
``PING_URL`` (several URLs can be separated by commas) and, optionally, ``PING_INTERVAL`` in seconds.

It sends a plain GET (a HEAD is not enough to wake some hosts), follows redirects, and throws the
body away. Logging is quiet on purpose: the first result, every failure, and every recovery.
"""
import asyncio
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DEFAULT_INTERVAL = 300  # 5 minutes
MIN_INTERVAL = 30  # don't let a typo turn the pinger into a flood
TIMEOUT = 30
READ_LIMIT = 64 * 1024  # enough to complete the response; the content is not needed
USER_AGENT = "tgindex-pinger/1.0"


def parse_urls(text: Any) -> List[str]:
    """Comma/space/newline separated http(s) links; anything else is dropped with a warning."""
    out: List[str] = []
    for part in str(text or "").replace("\n", ",").replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        p = urlsplit(part)
        if p.scheme.lower() in ("http", "https") and p.hostname:
            if part not in out:
                out.append(part)
        else:
            log.warning("Pinger: ignoring %r (use a full http:// or https:// link)", part[:80])
    return out


@dataclass
class Target:
    url: str
    ok: Optional[bool] = None  # None until the first ping finished
    status: int = 0
    error: str = ""
    ms: int = 0
    last: float = 0.0
    failures: int = 0  # consecutive
    total: int = 0


def _fetch(url: str) -> int:
    """Blocking GET (runs in a thread). Returns the HTTP status; raises on network errors."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            r.read(READ_LIMIT)
            return r.status
    except urllib.error.HTTPError as e:  # the site answered, just not with 2xx
        return e.code


class Pinger:
    def __init__(self, urls: List[str], interval: float = DEFAULT_INTERVAL, min_interval: float = MIN_INTERVAL):
        self.interval = max(float(interval), float(min_interval))
        self.targets = [Target(u) for u in urls]
        self._task: Optional[asyncio.Task] = None

    @property
    def enabled(self) -> bool:
        return bool(self.targets)

    def start(self) -> None:
        if self.enabled and self._task is None:
            log.info("Pinger: %d URL(s) every %d s: %s", len(self.targets), self.interval,
                     ", ".join(t.url for t in self.targets))
            self._task = asyncio.ensure_future(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            began = time.monotonic()
            await asyncio.gather(*(self.ping(t) for t in self.targets))
            # Keep the schedule steady: slow responses must not stretch the interval.
            # (a response slower than the interval still leaves a short breather, never a tight loop)
            await asyncio.sleep(max(self.interval * 0.1, self.interval - (time.monotonic() - began)))

    async def ping(self, t: Target) -> None:
        first = t.ok is None
        was_ok = t.ok
        t0 = time.monotonic()
        try:
            t.status = await asyncio.to_thread(_fetch, t.url)
            t.error = ""
        except Exception as e:  # DNS, refused, timeout, TLS...
            t.status = 0
            t.error = (getattr(e, "reason", None) or e).__class__.__name__ + ": " + str(getattr(e, "reason", None) or e)[:120]
        t.ms = int((time.monotonic() - t0) * 1000)
        t.last = time.time()
        t.total += 1
        t.ok = 200 <= t.status < 400
        t.failures = 0 if t.ok else t.failures + 1
        if t.ok:
            if first or was_ok is False:
                log.info("Pinger: %s is %s (%s, %d ms)", t.url, "up" if first else "back up", t.status, t.ms)
            else:
                log.debug("Pinger: %s %s %d ms", t.url, t.status, t.ms)
        else:
            log.warning("Pinger: %s failed (%s), %d in a row", t.url, t.status or t.error, t.failures)

    def status(self) -> List[Dict[str, Any]]:
        return [{"url": t.url, "ok": t.ok, "status": t.status, "error": t.error, "ms": t.ms,
                 "last": t.last, "failures": t.failures, "pings": t.total} for t in self.targets]
