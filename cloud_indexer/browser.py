"""A real browser running on the server, shown inside the Restream tab.

Why: many stream links are signed for the IP address that opened the page and need a logged-in
session. If the browser runs on the same machine as ffmpeg, you log in yourself (2FA and captchas
included), play the video, and the link that appears is valid *for this server*. The app spots the
playlist/video request, and starting a restream from it reuses the browser's cookies, User-Agent and
Referer, all server-side (the cookies never travel to your own browser).

How: headless Chromium through Playwright, one session at a time, a persistent profile so logins
survive until the next redeploy. The page is streamed to the tab as JPEG frames over a WebSocket
(Chrome's screencast) and mouse/keyboard events come back the same way.

Everything that touches Playwright is in ``BrowserService.open`` and the few ``ctx``/``page`` calls of
``BrowserSession``; the rest (classification, input mapping, safety checks) works with plain fakes.
"""
import asyncio
import base64
import logging
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from .rclone_manager import RcloneError

log = logging.getLogger(__name__)

MB = 1024 * 1024
HLS_TYPES = {"application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"}
VIDEO_EXT = (".mp4", ".m4v", ".webm", ".mkv", ".mov", ".flv")
SEGMENT_EXT = (".ts", ".m4s", ".aac", ".cmfv", ".cmfa", ".vtt", ".webvtt", ".srt", ".m4a", ".mp3")
KEY_RE = re.compile(
    r"^(.|F([1-9]|1[0-2])|Enter|Tab|Backspace|Delete|Escape|Arrow(Up|Down|Left|Right)|Home|End|PageUp|PageDown|"
    r"Shift|Control|Alt|Meta|Insert|CapsLock)$", re.S)
BUTTONS = {"left", "right", "middle"}
# Well-known ad/analytics hosts, skipped in lite mode (they cost memory and CPU, nothing to log in).
# Deliberately NOT included: anything login or captcha flows use (google.com, gstatic.com, facebook.net...).
TRACKER_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "googleadservices.com", "googletagservices.com",
    "google-analytics.com", "googletagmanager.com", "adservice.google.com", "adnxs.com", "criteo.com",
    "criteo.net", "taboola.com", "outbrain.com", "scorecardresearch.com", "quantserve.com", "hotjar.com",
    "popads.net", "popcash.net", "propellerads.com", "exoclick.com", "juicyads.com", "trafficjunky.com",
    "adsterra.com", "clickadu.com", "hilltopads.net", "pubmatic.com", "rubiconproject.com", "openx.net",
    "casalemedia.com", "amazon-adsystem.com", "adform.net", "mc.yandex.ru",
)
HOST_TTL = 60.0


class BrowserError(RcloneError):
    """A problem the user can fix. The message is safe to show."""


@dataclass
class BrowserConfig:
    profile_dir: str = "/tmp/tgindex-browser"
    width: int = 960  # a smaller picture is far cheaper to render, encode and send
    height: int = 540
    quality: int = 45  # JPEG quality of the screencast
    # Cap on the frame rate. Done by delaying Chrome's frame acknowledgement, never by skipping frames:
    # a skipped frame can be the last one of a change (a click), leaving a stale picture.
    frame_interval_ms: int = 100
    idle_minutes: int = 5  # no input for this long -> the browser is closed to free memory
    max_captures: int = 40
    # Lite mode (for small servers): the video itself is never loaded, only its link is noted.
    # Measured: ~80 MB less RAM and a quarter of the CPU on a page with a playing video.
    lite: bool = True


@dataclass
class Capture:
    id: str
    url: str
    kind: str  # hls | dash | video
    ua: str
    referer: str
    origin: str
    at: float

    def public(self) -> Dict[str, Any]:
        p = urlsplit(self.url)
        path = p.path if len(p.path) <= 70 else "…" + p.path[-69:]
        return {"id": self.id, "kind": self.kind, "host": p.hostname or "", "path": path, "url": self.url}


# ----------------------------------------------------------------- helpers ---


def classify(url: str, content_type: str = "", size: int = 0) -> Optional[str]:
    """What kind of restreamable source this response is, or None (segments, images, pages...)."""
    path = urlsplit(url).path.lower()
    ct = content_type.split(";")[0].strip().lower()
    if path.endswith(SEGMENT_EXT):
        return None
    if path.endswith(".m3u8") or ct in HLS_TYPES:
        return "hls"
    if path.endswith(".mpd") or ct == "application/dash+xml":
        return "dash"
    if path.endswith(VIDEO_EXT):
        return None if 0 < size < 200 * 1024 else "video"  # tiny files are previews/ads
    if ct.startswith("video/") and ct != "video/mp2t" and size >= MB:
        return "video"  # no extension: only big responses (small ones are fragments)
    return None


def is_tracker(host: str) -> bool:
    host = (host or "").lower()
    return any(host == t or host.endswith("." + t) for t in TRACKER_HOSTS)


def classify_request(url: str, resource_type: str) -> Optional[str]:
    """Source kind judged from the request alone (lite mode aborts media, so no response will come)."""
    kind = classify(url)
    if kind:
        return kind
    # An audio/video element asked for it: it is the media, whatever the URL looks like.
    if resource_type == "media" and not urlsplit(url).path.lower().endswith(SEGMENT_EXT):
        return "video"
    return None


def response_size(headers: Dict[str, str]) -> int:
    m = re.search(r"/(\d+)\s*$", headers.get("content-range", ""))
    if m:
        return int(m.group(1))
    try:
        return int(headers.get("content-length", "0"))
    except ValueError:
        return 0


def normalize_url(text: Any) -> Optional[str]:
    """What the address bar accepts: http(s) links, or a bare domain."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text or len(text) > 4000 or any(c in text for c in "\r\n\x00 "):
        return None
    if "://" not in text:
        text = "https://" + text
    p = urlsplit(text)
    if p.scheme.lower() not in ("http", "https") or not p.hostname or "." not in p.hostname and p.hostname != "localhost":
        return None
    return text


# ----------------------------------------------------------------- session ---


class BrowserSession:
    def __init__(self, ctx, cfg: BrowserConfig, host_check: Callable[[str], Awaitable[None]],
                 playwright=None, on_idle: Optional[Callable[[], Awaitable[None]]] = None):
        self.ctx, self.cfg, self.pw = ctx, cfg, playwright
        self._host_check = host_check
        self._on_idle = on_idle
        self.pages: List[Any] = []
        self.page = None
        self.ua = ""
        self.captures: List[Capture] = []
        self.closed = False
        self.last_input = time.time()
        self._subs: Set[asyncio.Queue] = set()
        self._frame: Optional[bytes] = None
        self._state: Dict[str, Any] = {}
        self._cdp = None
        self._ua_sessions: List[Any] = []  # must stay attached: Chrome drops the override on detach
        self._host_cache: Dict[str, Tuple[float, bool]] = {}
        self._tasks: Set[asyncio.Task] = set()
        self._loop_task: Optional[asyncio.Task] = None

    # -- startup / shutdown
    def _spawn(self, coro) -> None:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def start(self) -> None:
        await self.ctx.route("**/*", self._route)
        page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        # Headless Chrome announces itself in the User-Agent; sites (and signed links) notice.
        self.ua = (await page.evaluate("navigator.userAgent")).replace("HeadlessChrome", "Chrome")
        # Covers the very first request of pages opened later (pop-ups), before their override lands.
        await self.ctx.set_extra_http_headers({"User-Agent": self.ua})
        self.ctx.on("page", lambda p: self._spawn(self._adopt(p)))
        self.ctx.on("response", self._on_response)
        for p in list(self.ctx.pages):
            await self._adopt(p)
        self._loop_task = asyncio.ensure_future(self._loop())

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for t in [self._loop_task, *self._tasks]:
            if t:
                t.cancel()
        for q in list(self._subs):
            self._put(q, ("json", {"t": "closed"}))
        try:
            await self.ctx.close()
        except Exception:
            log.debug("closing browser context", exc_info=True)
        if self.pw is not None:
            try:
                await self.pw.stop()
            except Exception:
                log.debug("stopping playwright", exc_info=True)

    # -- pages and tabs
    async def _adopt(self, page) -> None:
        if self.closed or page in self.pages:
            return
        try:
            cdp = await self.ctx.new_cdp_session(page)
            await cdp.send("Network.setUserAgentOverride", {"userAgent": self.ua})
            self._ua_sessions.append(cdp)  # NOT detached: detaching would undo the override
        except Exception:
            log.debug("user agent override failed", exc_info=True)
        self.pages.append(page)
        page.on("close", lambda *_: self._spawn(self._page_closed(page)))
        await self._activate(page)

    async def _page_closed(self, page) -> None:
        if page in self.pages:
            self.pages.remove(page)
        self._ua_sessions = self._ua_sessions[-8:]  # sessions of closed tabs die with their page
        if self.closed:
            return
        if page is self.page:
            if self.pages:
                await self._activate(self.pages[-1])
            else:
                self.page = None
                await self.ctx.new_page()  # always keep one tab (its "page" event adopts it)

    async def _activate(self, page) -> None:
        self.page = page
        try:
            await page.bring_to_front()
            await self._screencast(page)
        except Exception:
            log.debug("activating page failed", exc_info=True)

    async def _screencast(self, page) -> None:
        if self._cdp is not None:
            try:
                await self._cdp.send("Page.stopScreencast")
                await self._cdp.detach()
            except Exception:
                pass
        cdp = await self.ctx.new_cdp_session(page)
        cdp.on("Page.screencastFrame", lambda ev: self._spawn(self._on_frame(cdp, ev)))
        await cdp.send("Page.startScreencast", {
            "format": "jpeg", "quality": self.cfg.quality, "maxWidth": self.cfg.width,
            "maxHeight": self.cfg.height, "everyNthFrame": 1})
        self._cdp = cdp
        try:  # an idle page sends no frames, so show the current picture right away
            self._push_frame(await page.screenshot(type="jpeg", quality=self.cfg.quality))
        except Exception:
            pass

    async def _on_frame(self, cdp, ev: Dict[str, Any]) -> None:
        try:
            self._push_frame(base64.b64decode(ev["data"]))
            if self.cfg.frame_interval_ms > 0:
                await asyncio.sleep(self.cfg.frame_interval_ms / 1000)  # Chrome sends the next frame only after the ack
            await cdp.send("Page.screencastFrameAck", {"sessionId": ev["sessionId"]})
        except Exception:
            log.debug("screencast frame", exc_info=True)

    # -- subscribers (WebSocket clients)
    @staticmethod
    def _put(q: asyncio.Queue, item: tuple) -> None:
        if q.full():  # slow client: drop the oldest message, never block the browser
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(item)

    def _push_frame(self, data: bytes) -> None:
        self._frame = data
        for q in list(self._subs):
            self._put(q, ("frame", data))

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        self._subs.add(q)
        self._put(q, ("json", self._state or self._build_state_sync()))
        if self._frame:
            self._put(q, ("frame", self._frame))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    # -- state
    def _build_state_sync(self, title: str = "") -> Dict[str, Any]:
        return {
            "t": "state", "w": self.cfg.width, "h": self.cfg.height,
            "url": self.page.url if self.page else "", "title": title,
            "tabs": [{"i": i, "title": getattr(p, "_title", "") or p.url[:40], "active": p is self.page}
                     for i, p in enumerate(self.pages)],
            "captures": [c.public() for c in self.captures],
        }

    async def _loop(self) -> None:
        while not self.closed:
            try:
                for p in self.pages:
                    try:
                        p._title = (await p.title())[:60]  # remembered for the tab strip
                    except Exception:
                        pass
                st = self._build_state_sync(getattr(self.page, "_title", "") if self.page else "")
                if st != self._state:
                    self._state = st
                    for q in list(self._subs):
                        self._put(q, ("json", st))
                if self.idle_for() > self.cfg.idle_minutes * 60 and self._on_idle:
                    await self._on_idle()
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("browser state loop", exc_info=True)
            await asyncio.sleep(0.5)

    def idle_for(self) -> float:
        return time.time() - self.last_input

    # -- safety: the browser must not be a way into the server's own network
    async def _host_ok(self, host: str) -> bool:
        now = time.monotonic()
        hit = self._host_cache.get(host)
        if hit and now - hit[0] < HOST_TTL:
            return hit[1]
        try:
            await self._host_check(host)
            ok = True
        except RcloneError:
            ok = False
        self._host_cache[host] = (now, ok)
        return ok

    async def _route(self, route) -> None:
        url = route.request.url
        scheme = urlsplit(url).scheme.lower()
        try:
            if scheme in ("http", "https", "ws", "wss"):
                if not await self._host_ok(urlsplit(url).hostname or ""):
                    return await route.abort("blockedbyclient")
            elif scheme not in ("data", "blob", "about"):
                return await route.abort("blockedbyclient")
            if self.cfg.lite and scheme in ("http", "https") and self._skip_in_lite(route.request):
                return await route.abort("blockedbyclient")
            await route.continue_()
        except Exception:
            log.debug("route failed", exc_info=True)

    def _skip_in_lite(self, req) -> bool:
        """Lite mode: don't download video, audio, fonts, segments or known ad hosts. The link of a
        skipped video is still noted, so the person can use it."""
        url, rtype = req.url, req.resource_type
        parts = urlsplit(url)
        path = parts.path.lower()
        if is_tracker(parts.hostname or ""):
            return True
        if rtype in ("media", "font") or path.endswith(SEGMENT_EXT):
            kind = classify_request(url, rtype)
            if kind:
                self._add_capture(url, kind, req.headers)
            return True
        return False

    # -- finding streams
    def _add_capture(self, url: str, kind: str, rh: Dict[str, str]) -> None:
        referer = rh.get("referer") or (self.page.url if self.page else "")
        for c in self.captures:
            if c.url == url:
                self.captures.remove(c)
                break
        self.captures.insert(0, Capture(secrets.token_hex(4), url, kind, rh.get("user-agent", self.ua),
                                        referer, rh.get("origin", ""), time.time()))
        del self.captures[self.cfg.max_captures:]

    def _on_response(self, resp) -> None:
        try:
            if resp.status not in (200, 206):
                return
            h = resp.headers
            kind = classify(resp.url, h.get("content-type", ""), response_size(h))
            if not kind:
                return
            self._add_capture(resp.url, kind, resp.request.headers)
        except Exception:
            log.debug("sniffing failed", exc_info=True)

    async def stream_info(self, capture_id: str) -> Dict[str, Any]:
        """Everything ffmpeg needs to fetch a captured link the way this browser did."""
        cap = next((c for c in self.captures if c.id == capture_id), None)
        if cap is None:
            raise BrowserError("That link is no longer in the browser's list. Play the video in the browser again.", 404)
        cookies = [c for c in await self.ctx.cookies(cap.url) if not re.search(r"[\x00-\x1f;\s]", str(c.get("value", "")))]
        headers: Dict[str, str] = {}
        for name, val in (("User-Agent", cap.ua), ("Referer", cap.referer), ("Origin", cap.origin)):
            if val and "\n" not in val and "\r" not in val:
                headers[name] = val
        if cookies:
            headers["Cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        return {"url": cap.url, "headers": headers, "cookie_values": [str(c["value"]) for c in cookies]}

    # -- input from the person
    async def handle(self, msg: Dict[str, Any]) -> None:
        """One message from the tab. Anything malformed is ignored."""
        if self.closed or not isinstance(msg, dict):
            return
        self.last_input = time.time()
        t, page = msg.get("t"), self.page
        try:
            if t == "mouse" and page:
                await self._mouse(page, msg)
            elif t == "key" and page:
                key = msg.get("key")
                if isinstance(key, str) and KEY_RE.match(key):
                    await (page.keyboard.down(key) if msg.get("a") == "down" else page.keyboard.up(key))
            elif t == "text" and page:
                text = msg.get("text")
                if isinstance(text, str) and text:
                    await page.keyboard.insert_text(text[:2000])
            elif t == "nav" and page:
                await self._nav(page, msg)
            elif t == "tab":
                await self._tab(msg)
        except Exception:
            log.debug("input failed: %s", t, exc_info=True)

    async def _mouse(self, page, m: Dict[str, Any]) -> None:
        def frac(v: Any) -> float:
            return min(1.0, max(0.0, float(v)))

        x, y = frac(m.get("x", 0)) * self.cfg.width, frac(m.get("y", 0)) * self.cfg.height
        btn = m.get("b") if m.get("b") in BUTTONS else "left"
        a = m.get("a")
        if a == "move":
            await page.mouse.move(x, y)
        elif a == "down":
            await page.mouse.move(x, y)
            await page.mouse.down(button=btn, click_count=min(3, max(1, int(m.get("n", 1)))))
        elif a == "up":
            await page.mouse.up(button=btn, click_count=min(3, max(1, int(m.get("n", 1)))))
        elif a == "wheel":
            await page.mouse.move(x, y)
            await page.mouse.wheel(max(-2000.0, min(2000.0, float(m.get("dx", 0)))),
                                   max(-2000.0, min(2000.0, float(m.get("dy", 0)))))

    async def _nav(self, page, m: Dict[str, Any]) -> None:
        a = m.get("a")
        if a == "goto":
            url = normalize_url(m.get("url"))
            if url:
                self._spawn(self._goto(page, url))
        elif a == "back":
            self._spawn(self._quiet(page.go_back()))
        elif a == "forward":
            self._spawn(self._quiet(page.go_forward()))
        elif a == "reload":
            self._spawn(self._quiet(page.reload()))

    @staticmethod
    async def _quiet(coro) -> None:
        try:
            await coro
        except Exception:
            pass

    async def _goto(self, page, url: str) -> None:
        await self._quiet(page.goto(url, wait_until="commit", timeout=30000))

    async def _tab(self, m: Dict[str, Any]) -> None:
        i = m.get("i")
        if not isinstance(i, int) or not 0 <= i < len(self.pages):
            return
        if m.get("a") == "switch":
            await self._activate(self.pages[i])
        elif m.get("a") == "close":
            await self._quiet(self.pages[i].close())
        elif m.get("a") == "new":
            await self._quiet(self.ctx.new_page())


# ----------------------------------------------------------------- service ---


class BrowserService:
    """Owns the one browser the server will run at a time."""

    def __init__(self, cfg: Optional[BrowserConfig] = None,
                 host_check: Optional[Callable[[str], Awaitable[None]]] = None):
        self.cfg = cfg or BrowserConfig()
        self._host_check = host_check or _allow_all
        self.session: Optional[BrowserSession] = None
        self._lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        try:
            import playwright.async_api  # noqa: F401
            return True
        except ImportError:
            return False

    @property
    def is_open(self) -> bool:
        return bool(self.session and not self.session.closed)

    async def open(self) -> BrowserSession:
        async with self._lock:
            if self.is_open:
                return self.session  # type: ignore[return-value]
            try:
                from playwright.async_api import async_playwright
            except ImportError:
                raise BrowserError("The browser isn't installed on the server "
                                   "(pip install playwright && playwright install --with-deps chromium).", 500)
            os.makedirs(self.cfg.profile_dir, exist_ok=True)
            for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):  # left by a crash
                try:
                    os.remove(os.path.join(self.cfg.profile_dir, name))
                except OSError:
                    pass
            pw = await async_playwright().start()
            try:
                ctx = await pw.chromium.launch_persistent_context(
                    self.cfg.profile_dir, headless=True, locale="en-US",
                    viewport={"width": self.cfg.width, "height": self.cfg.height},
                    service_workers="block", accept_downloads=False,
                    args=self._chrome_args())
                sess = BrowserSession(ctx, self.cfg, self._host_check, playwright=pw, on_idle=self.close)
                await sess.start()
            except Exception as e:
                try:
                    await pw.stop()
                except Exception:
                    pass
                log.exception("browser failed to start")
                raise BrowserError("The browser couldn't start: " + (str(e).splitlines() or ["unknown error"])[0][:200], 500)
            self.session = sess
            return sess

    def _chrome_args(self) -> List[str]:
        args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--mute-audio",
                "--disable-blink-features=AutomationControlled", "--disk-cache-size=1", "--media-cache-size=1"]
        if self.cfg.lite:
            # Fewer helper processes (about 10 MB) and no background work; nothing a log-in needs.
            args += ["--in-process-gpu", "--no-zygote", "--disable-extensions", "--disable-background-networking",
                     "--disable-sync", "--disable-component-update", "--no-first-run", "--disable-breakpad"]
        else:
            args += ["--autoplay-policy=no-user-gesture-required"]
        return args

    async def close(self) -> None:
        sess, self.session = self.session, None
        if sess:
            await sess.close()

    async def reset_profile(self) -> None:
        """Forget every login."""
        await self.close()
        shutil.rmtree(self.cfg.profile_dir, ignore_errors=True)

    async def stream_info(self, capture_id: str) -> Dict[str, Any]:
        if not self.is_open:
            raise BrowserError("The browser is closed, so that link is gone. Open it and play the video again.", 404)
        return await self.session.stream_info(capture_id)  # type: ignore[union-attr]

    def status(self) -> Dict[str, Any]:
        return {"available": self.available, "open": self.is_open}


async def _allow_all(host: str) -> None:
    return None
