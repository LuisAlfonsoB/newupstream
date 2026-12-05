import asyncio
import logging
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app import pinger as pg


class Site:
    """A tiny local website whose behaviour the tests control."""

    def __init__(self):
        self.hits, self.mode, self.delay = [], "ok", 0.0
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                site.hits.append((time.monotonic(), self.path, self.headers.get("User-Agent")))
                if site.delay:
                    time.sleep(site.delay)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                code = 200 if site.mode == "ok" else 503
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"hello" * 1000)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class ParseTest(unittest.TestCase):
    def test_parse_urls(self):
        self.assertEqual(pg.parse_urls("https://a.com, http://b.org/x\nhttps://a.com"), ["https://a.com", "http://b.org/x"])
        self.assertEqual(pg.parse_urls(""), [])
        self.assertEqual(pg.parse_urls(None), [])
        with self.assertLogs("app.pinger", "WARNING"):
            self.assertEqual(pg.parse_urls("ftp://x.com, example.com, javascript:alert(1), https://ok.com"), ["https://ok.com"])

    def test_interval_cannot_be_a_flood(self):
        self.assertEqual(pg.Pinger(["https://a.com"], 1).interval, pg.MIN_INTERVAL)
        self.assertEqual(pg.Pinger(["https://a.com"]).interval, 300)  # 5 minutes by default
        self.assertFalse(pg.Pinger([]).enabled)


class PingTest(unittest.TestCase):
    def setUp(self):
        self.site = Site()

    def tearDown(self):
        self.site.close()

    def test_pings_repeatedly_on_schedule_and_identifies_itself(self):
        async def go():
            p = pg.Pinger([self.site.url], interval=0.3, min_interval=0.1)
            p.start()
            await asyncio.sleep(1.1)
            await p.stop()
            return p
        p = run(go())
        times = [h[0] for h in self.site.hits]
        self.assertGreaterEqual(len(times), 3)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertTrue(all(0.2 < g < 0.5 for g in gaps), gaps)  # steady cadence
        self.assertEqual(self.site.hits[0][2], pg.USER_AGENT)
        st = p.status()[0]
        self.assertTrue(st["ok"] and st["status"] == 200 and st["failures"] == 0 and st["pings"] >= 3)

    def test_slow_site_does_not_stretch_the_interval(self):
        self.site.delay = 0.25

        async def go():
            p = pg.Pinger([self.site.url], interval=0.5, min_interval=0.1)
            p.start()
            await asyncio.sleep(1.7)
            await p.stop()
        run(go())
        times = [h[0] for h in self.site.hits]
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertTrue(all(0.4 < g < 0.65 for g in gaps), gaps)  # ~0.5 s from start to start, not 0.75

    def test_failure_then_recovery_is_tracked_and_logged(self):
        async def go():
            p = pg.Pinger([self.site.url])
            t = p.targets[0]
            await p.ping(t)
            self.assertTrue(t.ok)
            self.site.mode = "down"
            await p.ping(t)
            await p.ping(t)
            failed = (t.ok, t.status, t.failures)
            self.site.mode = "ok"
            await p.ping(t)
            return failed, (t.ok, t.failures)
        with self.assertLogs("app.pinger", "INFO") as cm:
            failed, recovered = run(go())
        self.assertEqual(failed, (False, 503, 2))
        self.assertEqual(recovered, (True, 0))
        text = "\n".join(cm.output)
        self.assertIn("is up", text)
        self.assertIn("failed (503), 2 in a row", text)
        self.assertIn("back up", text)

    def test_unreachable_site_is_a_failure_not_a_crash(self):
        async def go():
            p = pg.Pinger(["http://127.0.0.1:9/"])  # nothing listens here
            await p.ping(p.targets[0])
            return p.status()[0]
        with self.assertLogs("app.pinger", "WARNING"):
            st = run(go())
        self.assertFalse(st["ok"])
        self.assertEqual(st["status"], 0)
        self.assertTrue(st["error"])

    def test_redirects_are_followed_and_several_urls_work_together(self):
        other = Site()
        try:
            async def go():
                p = pg.Pinger([self.site.url + "/redirect", other.url], interval=0.3, min_interval=0.1)
                p.start()
                await asyncio.sleep(0.5)
                await p.stop()
                return p.status()
            st = run(go())
        finally:
            other.close()
        self.assertTrue(all(s["ok"] for s in st), st)
        self.assertTrue(any(h[1] == "/redirect" for h in self.site.hits))
        self.assertTrue(len(other.hits) >= 1)

    def test_stop_is_clean_and_disabled_pinger_does_nothing(self):
        async def go():
            p = pg.Pinger([self.site.url], interval=0.2, min_interval=0.1)
            p.start()
            p.start()  # a second start must not double the pings
            await asyncio.sleep(0.35)
            await p.stop()
            n = len(self.site.hits)
            await asyncio.sleep(0.5)
            off = pg.Pinger([])
            off.start()
            await off.stop()
            return n, len(self.site.hits)
        n, after = run(go())
        self.assertEqual(n, after)  # nothing after stop()
        self.assertLessEqual(n, 3)


if __name__ == "__main__":
    unittest.main()
