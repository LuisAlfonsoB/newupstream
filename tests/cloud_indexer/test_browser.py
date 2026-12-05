"""The in-app browser, tested with fake Playwright objects (no Chromium needed)."""
import asyncio
import base64
import os
import tempfile
import time
import unittest

from app import browser as br
from app import restream as rs
from cloud_indexer.rclone_manager import RcloneError


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class Rec:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def f(*a, **k):
            self.calls.append((name, a, k))
        return f


class FakeCDP:
    def __init__(self):
        self.sent, self.handlers, self.detached = [], {}, False

    async def send(self, method, params=None):
        self.sent.append((method, params))

    def on(self, ev, cb):
        self.handlers[ev] = cb

    async def detach(self):
        self.detached = True


class FakePage:
    def __init__(self, url="about:blank"):
        self.url, self.mouse, self.keyboard, self.handlers = url, Rec(), Rec(), {}
        self.calls, self.closed = [], False

    async def evaluate(self, js):
        return "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/124.0 Safari/537.36"

    async def title(self):
        return "Title " + self.url[-6:]

    async def bring_to_front(self):
        pass

    async def screenshot(self, **k):
        return b"\xff\xd8shot"

    async def goto(self, url, **k):
        self.calls.append(("goto", url, k))
        self.url = url

    async def go_back(self):
        self.calls.append(("back",))

    async def reload(self):
        self.calls.append(("reload",))

    async def close(self):
        self.closed = True
        cb = self.handlers.get("close")
        if cb:
            cb()

    def on(self, ev, cb):
        self.handlers[ev] = cb


class FakeCtx:
    def __init__(self):
        self.pages, self.handlers, self.cdps, self.routes = [], {}, [], []
        self.cookie_list, self.closed = [], False

    async def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    def on(self, ev, cb):
        self.handlers[ev] = cb

    async def new_page(self):
        p = FakePage()
        self.pages.append(p)
        cb = self.handlers.get("page")
        if cb:
            cb(p)
        return p

    async def new_cdp_session(self, page):
        c = FakeCDP()
        self.cdps.append(c)
        return c

    async def cookies(self, url):
        return self.cookie_list

    async def set_extra_http_headers(self, headers):
        self.extra_headers = headers

    async def close(self):
        self.closed = True


class FakeResp:
    def __init__(self, url, status=200, ct="", extra=None, req=None):
        self.url, self.status = url, status
        self.headers = {"content-type": ct, **(extra or {})}
        self.request = type("R", (), {"headers": req or {"user-agent": "UA/1", "referer": "https://site.com/watch", "origin": "https://site.com"}})()


async def blocked_loopback(host):
    if host in ("127.0.0.1", "localhost", "169.254.169.254"):
        raise rs.RestreamError("Addresses on this server itself aren't allowed.")


async def make_session(**cfg):
    ctx = FakeCtx()
    s = br.BrowserSession(ctx, br.BrowserConfig(**cfg), blocked_loopback)
    await s.start()
    return s, ctx


class ClassifyTest(unittest.TestCase):
    def test_classify(self):
        c = br.classify
        self.assertEqual(c("https://a.com/x/index-v1-a1.m3u8?hash=1"), "hls")
        self.assertEqual(c("https://a.com/x", "application/vnd.apple.mpegurl; charset=utf-8"), "hls")
        self.assertEqual(c("https://a.com/m.mpd"), "dash")
        self.assertEqual(c("https://a.com/v.mp4", "video/mp4", 50 * br.MB), "video")
        self.assertIsNone(c("https://a.com/v.mp4", "video/mp4", 20 * 1024))  # preview/ad
        self.assertIsNone(c("https://a.com/seg1.ts", "video/mp2t"))
        self.assertIsNone(c("https://a.com/seg1.m4s", "video/mp4", 5 * br.MB))
        self.assertIsNone(c("https://a.com/frag", "video/mp4", 100 * 1024))  # no extension, small: fragment
        self.assertEqual(c("https://a.com/stream", "video/mp4", 8 * br.MB), "video")
        self.assertIsNone(c("https://a.com/app.js", "application/javascript"))
        self.assertIsNone(c("https://a.com/page", "text/html"))

    def test_size_and_urls(self):
        self.assertEqual(br.response_size({"content-range": "bytes 0-99/5000"}), 5000)
        self.assertEqual(br.response_size({"content-length": "42"}), 42)
        self.assertEqual(br.response_size({"content-length": "x"}), 0)
        self.assertEqual(br.normalize_url("example.com/a"), "https://example.com/a")
        self.assertEqual(br.normalize_url("http://x.org"), "http://x.org")
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "chrome://settings", "a b.com", "", None, "ftp://x.com"):
            self.assertIsNone(br.normalize_url(bad), bad)


class SessionTest(unittest.TestCase):
    def test_start_adopts_page_sanitizes_ua_and_streams_frames(self):
        async def go():
            s, ctx = await make_session(frame_interval_ms=10)
            self.assertEqual(s.ua, "Mozilla/5.0 (X11; Linux x86_64) Chrome/124.0 Safari/537.36")  # no "Headless"
            self.assertEqual(len(s.pages), 1)
            self.assertTrue(any(m == "Page.startScreencast" for c in ctx.cdps for m, _ in c.sent))
            self.assertTrue(any(m == "Network.setUserAgentOverride" and "Headless" not in p["userAgent"]
                                for c in ctx.cdps for m, p in c.sent))
            ua_sessions = [c for c in ctx.cdps if any(m == "Network.setUserAgentOverride" for m, _ in c.sent)]
            self.assertTrue(ua_sessions and not any(c.detached for c in ua_sessions),
                            "the UA override session must stay attached or Chrome drops the override")
            self.assertEqual(ctx.extra_headers, {"User-Agent": s.ua})  # first request of pop-ups
            q = s.subscribe()
            kinds = []
            while not q.empty():
                kinds.append(q.get_nowait()[0])
            self.assertEqual(kinds, ["json", "frame"])  # state + the initial snapshot
            # a screencast frame reaches subscribers and is acknowledged
            cdp = [c for c in ctx.cdps if "Page.screencastFrame" in c.handlers][-1]
            cdp.handlers["Page.screencastFrame"]({"data": base64.b64encode(b"JPEGDATA").decode(), "sessionId": 7})
            await asyncio.sleep(0.05)
            got = []
            while not q.empty():
                got.append(q.get_nowait())
            self.assertIn(("frame", b"JPEGDATA"), got)  # (a state update may arrive first)
            self.assertIn(("Page.screencastFrameAck", {"sessionId": 7}), cdp.sent)
            await s.close()
            self.assertTrue(ctx.closed)
        run(go())

    def test_slow_client_never_blocks_and_gets_newest(self):
        async def go():
            s, _ = await make_session()
            q = s.subscribe()
            for i in range(50):
                s._push_frame(b"f%d" % i)
            self.assertLessEqual(q.qsize(), 4)
            last = None
            while not q.empty():
                last = q.get_nowait()
            self.assertEqual(last, ("frame", b"f49"))
            await s.close()
        run(go())

    def test_popup_becomes_active_tab_and_last_tab_is_replaced(self):
        async def go():
            s, ctx = await make_session()
            first = s.page
            await s._tab({"a": "new", "i": 0})
            await asyncio.sleep(0.05)
            self.assertEqual(len(s.pages), 2)
            self.assertIsNot(s.page, first)
            await s._tab({"a": "switch", "i": 0})
            self.assertIs(s.page, first)
            await s._tab({"a": "close", "i": 0})
            await asyncio.sleep(0.05)
            self.assertEqual(len(s.pages), 1)
            await s.pages[0].close()  # closing the very last tab opens a fresh one
            await asyncio.sleep(0.1)
            self.assertEqual(len(s.pages), 1)
            self.assertTrue(s.page is not None)
            await s.close()
        run(go())


class SniffTest(unittest.TestCase):
    def test_captures_dedupe_order_and_limits(self):
        async def go():
            s, _ = await make_session(max_captures=3)
            s._on_response(FakeResp("https://cdn.a.com/seg1.ts", ct="video/mp2t"))
            s._on_response(FakeResp("https://cdn.a.com/forbidden.m3u8", status=403))
            self.assertEqual(s.captures, [])
            s._on_response(FakeResp("https://cdn.a.com/a.m3u8?h=1", ct="application/vnd.apple.mpegurl"))
            s._on_response(FakeResp("https://cdn.a.com/b.mpd"))
            s._on_response(FakeResp("https://cdn.a.com/a.m3u8?h=1"))  # repeat -> moved to the front, not duplicated
            self.assertEqual([c.url for c in s.captures], ["https://cdn.a.com/a.m3u8?h=1", "https://cdn.a.com/b.mpd"])
            for i in range(5):
                s._on_response(FakeResp(f"https://cdn.a.com/v{i}.m3u8"))
            self.assertEqual(len(s.captures), 3)
            self.assertEqual(s.captures[0].url, "https://cdn.a.com/v4.m3u8")
            await s.close()
        run(go())

    def test_stream_info_uses_browser_cookies_and_headers(self):
        async def go():
            s, ctx = await make_session()
            ctx.cookie_list = [{"name": "sid", "value": "SECRETVALUE123"}, {"name": "bad", "value": "x;y"},
                               {"name": "t", "value": "TOKEN-ABCDEF"}]
            s._on_response(FakeResp("https://cdn.a.com/a.m3u8?hash=1"))
            info = await s.stream_info(s.captures[0].id)
            self.assertEqual(info["url"], "https://cdn.a.com/a.m3u8?hash=1")
            self.assertEqual(info["headers"], {"User-Agent": "UA/1", "Referer": "https://site.com/watch",
                                               "Origin": "https://site.com", "Cookie": "sid=SECRETVALUE123; t=TOKEN-ABCDEF"})
            self.assertEqual(info["cookie_values"], ["SECRETVALUE123", "TOKEN-ABCDEF"])
            with self.assertRaises(br.BrowserError):
                await s.stream_info("nope")
            await s.close()
        run(go())


class InputTest(unittest.TestCase):
    def test_mouse_keyboard_text_nav(self):
        async def go():
            s, _ = await make_session(width=1000, height=500)
            p = s.page
            await s.handle({"t": "mouse", "a": "down", "x": 0.5, "y": 0.5, "b": "right", "n": 2})
            await s.handle({"t": "mouse", "a": "up", "x": 0.5, "y": 0.5, "b": "right", "n": 2})
            await s.handle({"t": "mouse", "a": "move", "x": 9, "y": -3})  # clamped into the page
            await s.handle({"t": "mouse", "a": "wheel", "x": 0.1, "y": 0.1, "dx": 0, "dy": 99999})
            names = [(c[0], c[1], c[2]) for c in p.mouse.calls]
            self.assertIn(("move", (500.0, 250.0), {}), names)
            self.assertIn(("down", (), {"button": "right", "click_count": 2}), names)
            self.assertIn(("move", (1000.0, 0.0), {}), names)
            self.assertIn(("wheel", (0.0, 2000.0), {}), names)  # capped
            await s.handle({"t": "key", "a": "down", "key": "Enter"})
            await s.handle({"t": "key", "a": "up", "key": "a"})
            await s.handle({"t": "key", "a": "down", "key": "F13"})  # not allowed
            await s.handle({"t": "key", "a": "down", "key": "Enter; rm -rf"})
            await s.handle({"t": "key", "a": "down", "key": 5})
            self.assertEqual([c[:2] for c in p.keyboard.calls], [("down", ("Enter",)), ("up", ("a",))])
            await s.handle({"t": "text", "text": "x" * 5000})
            self.assertEqual(len(p.keyboard.calls[-1][1][0]), 2000)
            for junk in ({"t": "mouse", "a": "move", "x": "NaN?"}, {"t": "zzz"}, "string", None, {"t": "mouse"}):
                await s.handle(junk)  # never raises
            await s.handle({"t": "nav", "a": "goto", "url": "javascript:alert(1)"})
            await s.handle({"t": "nav", "a": "goto", "url": "file:///etc/passwd"})
            await s.handle({"t": "nav", "a": "goto", "url": "example.com/x"})
            await s.handle({"t": "nav", "a": "back"})
            await asyncio.sleep(0.05)
            gotos = [c for c in p.calls if c[0] == "goto"]
            self.assertEqual([g[1] for g in gotos], ["https://example.com/x"])
            self.assertIn(("back",), p.calls)
            await s.close()
        run(go())


class SafetyTest(unittest.TestCase):
    def test_route_blocks_internal_hosts_and_odd_schemes_and_caches(self):
        calls = []

        async def check(host):
            calls.append(host)
            await blocked_loopback(host)

        class Route:
            def __init__(self, url, rtype="document"):
                self.request = type("Rq", (), {"url": url, "resource_type": rtype, "headers": {"user-agent": "UA"}})()
                self.result = None

            async def abort(self, reason):
                self.result = "abort"

            async def continue_(self):
                self.result = "continue"

        async def go():
            ctx = FakeCtx()
            s = br.BrowserSession(ctx, br.BrowserConfig(), check)
            out = {}
            for u in ("http://127.0.0.1:8080/restream", "http://localhost/x", "http://169.254.169.254/latest/meta-data",
                      "https://example.com/a", "https://example.com/b", "file:///etc/passwd", "ftp://x.com/a",
                      "data:text/html,hi", "blob:https://example.com/uuid", "chrome://settings"):
                r = Route(u)
                await s._route(r)
                out[u] = r.result
            return out
        out = run(go())
        self.assertEqual(out["http://127.0.0.1:8080/restream"], "abort")
        self.assertEqual(out["http://localhost/x"], "abort")
        self.assertEqual(out["http://169.254.169.254/latest/meta-data"], "abort")
        self.assertEqual(out["https://example.com/a"], "continue")
        self.assertEqual(out["file:///etc/passwd"], "abort")
        self.assertEqual(out["ftp://x.com/a"], "abort")
        self.assertEqual(out["chrome://settings"], "abort")
        self.assertEqual(out["data:text/html,hi"], "continue")
        self.assertEqual(out["blob:https://example.com/uuid"], "continue")
        self.assertEqual(calls.count("example.com"), 1)  # verdict cached

    def test_idle_session_asks_to_be_closed(self):
        async def go():
            fired = []

            async def on_idle():
                fired.append(1)

            ctx = FakeCtx()
            s = br.BrowserSession(ctx, br.BrowserConfig(idle_minutes=1), blocked_loopback, on_idle=on_idle)
            await s.start()
            s.last_input = time.time() - 3600
            await asyncio.sleep(0.8)
            await s.close()
            return fired
        self.assertTrue(run(go()))


class LiteTest(unittest.TestCase):
    class Route:
        def __init__(self, url, rtype):
            self.request = type("Rq", (), {"url": url, "resource_type": rtype,
                                           "headers": {"user-agent": "UA/1", "referer": "https://site.com/w"}})()
            self.result = None

        async def abort(self, reason):
            self.result = "abort"

        async def continue_(self):
            self.result = "continue"

    def _route(self, lite, *cases):
        async def go():
            s = br.BrowserSession(FakeCtx(), br.BrowserConfig(lite=lite), blocked_loopback)
            out = []
            for url, rtype in cases:
                r = self.Route(url, rtype)
                await s._route(r)
                out.append(r.result)
            return out, s
        return run(go())

    def test_lite_skips_heavy_things_but_keeps_what_login_and_sniffing_need(self):
        out, s = self._route(
            True,
            ("https://site.com/login", "document"), ("https://site.com/app.js", "script"),
            ("https://site.com/logo.png", "image"), ("https://site.com/f.woff2", "font"),
            ("https://cdn.a.com/index.m3u8?h=1", "xhr"), ("https://cdn.a.com/seg1.ts", "fetch"),
            ("https://cdn.a.com/seg2.m4s", "xhr"), ("https://cdn.a.com/movie.mp4", "media"),
            ("https://cdn.a.com/stream?id=7", "media"), ("https://ads.doubleclick.net/x.js", "script"),
            ("https://notdoubleclick.net/x.js", "script"), ("https://www.google.com/recaptcha/api.js", "script"))
        self.assertEqual(out, ["continue", "continue", "continue", "abort", "continue", "abort", "abort",
                               "abort", "abort", "abort", "continue", "continue"])
        # the skipped videos are still offered as links; playlists pass through and are sniffed on response
        urls = {c.url: c.kind for c in s.captures}
        self.assertEqual(urls, {"https://cdn.a.com/movie.mp4": "video", "https://cdn.a.com/stream?id=7": "video"})

    def test_lite_off_downloads_everything_but_still_blocks_internal_hosts(self):
        out, s = self._route(False, ("https://cdn.a.com/movie.mp4", "media"), ("https://site.com/f.woff2", "font"),
                             ("http://127.0.0.1/x", "document"))
        self.assertEqual(out, ["continue", "continue", "abort"])
        self.assertEqual(s.captures, [])

    def test_tracker_matching_is_label_aligned(self):
        self.assertTrue(br.is_tracker("ads.doubleclick.net"))
        self.assertTrue(br.is_tracker("doubleclick.net"))
        self.assertFalse(br.is_tracker("notdoubleclick.net"))
        self.assertFalse(br.is_tracker("doubleclick.net.evil.com"))
        self.assertFalse(br.is_tracker("www.google.com"))

    def test_frame_rate_is_capped_by_delaying_the_ack_never_by_dropping_frames(self):
        async def go():
            s, ctx = await make_session(frame_interval_ms=200)
            cdp = [c for c in ctx.cdps if "Page.screencastFrame" in c.handlers][-1]
            q = s.subscribe()
            while not q.empty():
                q.get_nowait()
            cdp.handlers["Page.screencastFrame"]({"data": base64.b64encode(b"LAST").decode(), "sessionId": 1})
            await asyncio.sleep(0.05)
            early = [m for m, _ in cdp.sent if m == "Page.screencastFrameAck"]
            frames_now = [x for x in [q.get_nowait() for _ in range(q.qsize())] if x[0] == "frame"]
            await asyncio.sleep(0.3)
            late = [m for m, _ in cdp.sent if m == "Page.screencastFrameAck"]
            await s.close()
            return early, late, frames_now
        early, late, frames_now = run(go())
        self.assertEqual(frames_now, [("frame", b"LAST")])  # the picture is delivered immediately
        self.assertEqual(early, [])  # but Chrome is held back before it may send the next one
        self.assertEqual(len(late), 1)

    def test_lighter_picture_and_launch_flags(self):
        async def go():
            s, ctx = await make_session()
            sent = [p for c in ctx.cdps for m, p in c.sent if m == "Page.startScreencast"][0]
            await s.close()
            return sent
        sent = run(go())
        self.assertEqual((sent["maxWidth"], sent["maxHeight"], sent["quality"], sent["everyNthFrame"]), (960, 540, 45, 1))
        lite = br.BrowserService(br.BrowserConfig(lite=True))._chrome_args()
        full = br.BrowserService(br.BrowserConfig(lite=False))._chrome_args()
        self.assertIn("--in-process-gpu", lite)
        self.assertNotIn("--in-process-gpu", full)
        self.assertIn("--autoplay-policy=no-user-gesture-required", full)
        self.assertIn("--no-sandbox", lite + full)


class ManagerTest(unittest.TestCase):
    def _run(self, capture_source):
        argsfile = tempfile.mktemp()
        script = tempfile.mktemp(suffix=".sh")
        with open(script, "w") as f:
            f.write(f'#!/bin/bash\necho "$@" | tr "\\n\\r" "  " > {argsfile}\necho "Cookie leaked sid=SECRETVALUE123" >&2\nexit 3\n')
        os.chmod(script, 0o755)

        class FakeBrowser:
            async def stream_info(self, cid):
                if cid != "abc":
                    raise br.BrowserError("gone", 404)
                return {"url": "https://cdn.a.com/a.m3u8?hash=1",
                        "headers": {"User-Agent": "BrowserUA/9", "Referer": "https://site.com/watch",
                                    "Cookie": "sid=SECRETVALUE123; t=TOKEN-ABCDEF"},
                        "cookie_values": ["SECRETVALUE123", "TOKEN-ABCDEF"]}

            closed = []

            async def close(self):
                self.closed.append(1)

            def status(self):
                return {"available": True, "open": True}

        fb = FakeBrowser()
        fb.closed = []
        m = rs.RestreamManager(None, ffmpeg=script, browser=fb, allow_private=True)

        async def go():
            t = await m.start({"source": capture_source, "capture": "abc", "rtmp": "rtmp://e.com/live", "key": "k", "retry": False})
            await asyncio.wait_for(t.runner, 15)
            return t
        t = run(go())
        with open(argsfile) as f:
            args = f.read()
        self.closed_browser = bool(fb.closed)
        return t, args

    def test_capture_headers_reach_ffmpeg_and_are_masked(self):
        t, args = self._run("https://cdn.a.com/a.m3u8?hash=1")
        self.assertIn("User-Agent: BrowserUA/9", args)
        self.assertIn("Cookie: sid=SECRETVALUE123; t=TOKEN-ABCDEF", args)
        self.assertIn("Referer: https://site.com/watch", args)
        self.assertNotIn("-cookies", args)  # saved cookies are not mixed in
        self.assertIn("browser's cookies", " ".join(t.log))
        self.assertTrue(self.closed_browser, "the browser must be closed once the restream has what it needs")
        shown = " ".join(t.log) + str(t.public())
        self.assertNotIn("SECRETVALUE123", shown)
        self.assertNotIn("TOKEN-ABCDEF", shown)

    def test_edited_source_ignores_the_capture(self):
        _, args = self._run("https://cdn.a.com/other.m3u8")
        self.assertFalse(self.closed_browser)  # nothing was taken from it, so it stays open
        self.assertNotIn("SECRETVALUE123", args)
        self.assertNotIn("BrowserUA", args)


if __name__ == "__main__":
    unittest.main()
