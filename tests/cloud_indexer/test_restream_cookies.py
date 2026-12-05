import asyncio
import os
import tempfile
import time
import unittest

from app import restream as rs
from cloud_indexer.restream_cookies import CookieError, CookieStore, ffmpeg_cookie_arg, parse_cookies

NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".site.com\tTRUE\t/\tTRUE\t0\tsid\tABCDEF123456\n"
    "#HttpOnly_.site.com\tTRUE\t/\tTRUE\t0\ttoken\tTOKEN-VALUE-1\n"
    "www.other.com\tFALSE\t/\tFALSE\t0\tsid\tOTHER-SITE-VALUE\n"
    ".site.com\tTRUE\t/\tTRUE\t1\texpired\tOLDVALUE1\n"
)


class ParseTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(len(parse_cookies(NETSCAPE)), 4)
        js = '[{"name":"a","value":"b","domain":".x.com","hostOnly":false,"expirationDate":4102444800}]'
        c = parse_cookies(js)[0]
        self.assertTrue(c.subdomains and c.domain == "x.com" and c.expires == 4102444800)
        self.assertEqual([(c.name, c.value) for c in parse_cookies("Cookie: a=1; b=2")], [("a", "1"), ("b", "2")])
        self.assertEqual(parse_cookies('{"cookies":[{"name":"p","value":"q","domain":"y.com"}]}')[0].domain, "y.com")

    def test_rejects(self):
        for bad in ("", "   ", "nothing useful here", "[1,2]", "{bad json", None):
            with self.assertRaises(CookieError):
                parse_cookies(bad)
        # header injection attempts are dropped, not forwarded
        self.assertEqual(parse_cookies("a=1; b=x\r\nEvil: 1; c=3")[0].name, "a")
        self.assertTrue(all("\n" not in c.value and "\r" not in c.value for c in parse_cookies("a=1; b=x\r\nEvil: 1; c=3")))


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".json")
        self.st = CookieStore(self.path)
        self.st.add(parse_cookies(NETSCAPE))

    def tearDown(self):
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_matching_and_expiry(self):
        names = lambda u: sorted(c.name for c in self.st.for_url(u))  # noqa: E731
        self.assertEqual(names("https://cdn.site.com/hls/a.m3u8"), ["sid", "token"])  # subdomain, expired dropped
        self.assertEqual(names("https://site.com/x"), ["sid", "token"])
        self.assertEqual(names("https://notsite.com/x"), [])  # suffix must be a whole label
        self.assertEqual(names("https://other.com/x"), [])
        self.assertEqual(names("https://sub.www.other.com/x"), [])  # host-only cookie: exact host
        self.assertEqual(names("https://www.other.com/x"), ["sid"])

    def test_file_private_persistent_and_values_hidden(self):
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")
        self.assertEqual(len(CookieStore(self.path).cookies), 3)  # expired one not kept
        self.assertNotIn("ABCDEF123456", str(self.st.summary()))
        self.st.clear("site.com")
        self.assertEqual([d["domain"] for d in self.st.summary()], ["www.other.com"])
        self.st.clear()
        self.assertEqual(CookieStore(self.path).cookies, [])

    def test_newer_export_replaces(self):
        self.st.add(parse_cookies(".site.com\tTRUE\t/\tTRUE\t0\tsid\tNEWVALUE9999"))
        sid = [c for c in self.st.for_url("https://site.com/") if c.name == "sid"]
        self.assertEqual([c.value for c in sid], ["NEWVALUE9999"])


class ManagerTest(unittest.TestCase):
    def test_cookies_sent_only_to_matching_site_and_masked(self):
        log = tempfile.mktemp()
        script = tempfile.mktemp(suffix=".sh")
        with open(script, "w") as f:
            f.write(f'#!/bin/bash\necho "$@" | tr "\\n\\r" "  " > {log}\necho "bad ABCDEF123456 leaked" >&2\nexit 3\n')
        os.chmod(script, 0o755)
        path = tempfile.mktemp(suffix=".json")
        store = CookieStore(path)
        store.add(parse_cookies(NETSCAPE))
        m = rs.RestreamManager(None, ffmpeg=script, cookies=store, allow_private=True)

        async def go():
            t = await m.start({"source": "https://cdn.site.com/a.m3u8", "rtmp": "rtmp://e.com/live", "key": "k", "retry": False})
            await asyncio.wait_for(t.runner, 15)
            t2 = await m.start({"source": "https://elsewhere.com/a.m3u8", "rtmp": "rtmp://e.com/live", "key": "k", "retry": False})
            await asyncio.wait_for(t2.runner, 15)
            return t, t2

        t, t2 = asyncio.new_event_loop().run_until_complete(go())
        self.assertIn("2 saved cookie", " ".join(t.log))
        self.assertTrue(all("ABCDEF123456" not in l for l in t.log), t.log)  # masked in the shown log
        self.assertIn("No saved cookie matches", " ".join(t2.log))
        with open(log) as f:
            self.assertNotIn("OTHER-SITE-VALUE", f.read())  # other sites' cookies never reach ffmpeg
        os.remove(path)

    def test_proxy_validation(self):
        self.assertEqual(rs.clean_proxy("http://u:p@10.0.0.1:3128"), "http://u:p@10.0.0.1:3128")
        self.assertEqual(rs.clean_proxy(""), "")
        for bad in ("socks5://h:1080", "http://hostonly", "ftp://h:1", "http://h:99999999", "http://a b:1"):
            with self.assertRaises(rs.RestreamError):
                rs.clean_proxy(bad)


if __name__ == "__main__":
    unittest.main()
