"""Run from the project root:  python -m unittest discover -s tests -v"""
import asyncio
import json
import os
import stat
import tempfile
import unittest

from cloud_indexer.user_config import (
    ConfigError,
    ConfigStore,
    GistError,
    fetch_gist_config,
    normalize_config,
    parse_gist_id,
    resolve_sources,
)

GID = "aa5a315d61ae9438b18d0123456789ab"

CATALOG = {
    "abc": {"chat_id": -1001, "alias_id": "abc", "title": "Movies"},
    "def": {"chat_id": -1002, "alias_id": "def", "title": "Music"},
    "ghi": {"chat_id": -1003, "alias_id": "ghi", "title": "Books"},
}


def run(coro):
    return asyncio.run(coro)


def fake_http(routes):
    """routes: {url: (status, body_bytes_or_obj, headers)}; records calls."""
    calls = []

    async def http_get(url, headers):
        calls.append((url, headers))
        status, body, hdrs = routes[url]
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        return status, body, hdrs

    http_get.calls = calls
    return http_get


def gist_payload(files):
    return {"files": {n: {"filename": n, "content": c} for n, c in files.items()}}


class NormalizeTests(unittest.TestCase):
    def test_defaults(self):
        c = normalize_config({})
        self.assertIsNone(c["sources"])
        self.assertEqual(c["layout"]["columns"], 6)
        self.assertEqual(c["layout"]["rows"], 0)

    def test_bare_list_is_sources(self):
        c = normalize_config([-1001, "-1002", {"id": "def", "title": "  Tunes "}])
        self.assertEqual(
            c["sources"], [{"id": -1001}, {"id": -1002}, {"id": "def", "title": "Tunes"}]
        )

    def test_layout_values(self):
        c = normalize_config(
            {"layout": {"columns": "4", "rows": 3, "show_logos": False, "title": " Hi "}}
        )
        self.assertEqual(
            c["layout"],
            {"columns": 4, "rows": 3, "show_logos": False, "title": "Hi", "view": "grid"},
        )

    def test_view_option(self):
        self.assertEqual(normalize_config({"layout": {"view": "list"}})["layout"]["view"], "list")

    def test_rejects_bad_input(self):
        bad = [
            "text",
            42,
            {"layout": []},
            {"layout": {"columns": 0}},
            {"layout": {"columns": 13}},
            {"layout": {"columns": True}},
            {"layout": {"columns": "abc"}},
            {"layout": {"rows": -1}},
            {"layout": {"show_logos": "yes"}},
            {"layout": {"view": "tiles"}},
            {"sources": "nope"},
            {"sources": [{"title": "no id"}]},
            {"sources": [True]},
            {"sources": [1.5]},
            {"sources": ["has space"]},
            {"sources": [{"id": 1, "title": 5}]},
            {"sources": list(range(501))},
        ]
        for raw in bad:
            with self.subTest(raw=str(raw)[:50]), self.assertRaises(ConfigError):
                normalize_config(raw)


class ResolveTests(unittest.TestCase):
    def test_none_means_everything_in_discovery_order(self):
        active, missing = resolve_sources(normalize_config({}), CATALOG)
        self.assertEqual([s["alias"] for s in active], ["abc", "def", "ghi"])
        self.assertEqual(missing, [])

    def test_order_subset_rename_dedupe_and_missing(self):
        cfg = normalize_config(
            [{"id": -1003, "title": "Reads"}, "abc", -1003, -9999, "zzz"]
        )
        active, missing = resolve_sources(cfg, CATALOG)
        self.assertEqual([s["alias"] for s in active], ["ghi", "abc"])
        self.assertEqual(active[0]["title"], "Reads")
        self.assertEqual(active[0]["original_title"], "Books")
        self.assertEqual(missing, ["-9999", "zzz"])

    def test_empty_list_means_nothing(self):
        active, _ = resolve_sources(normalize_config({"sources": []}), CATALOG)
        self.assertEqual(active, [])


class ParseGistIdTests(unittest.TestCase):
    def test_accepts_common_forms(self):
        ok = [
            GID,
            f"https://gist.github.com/someone/{GID}",
            f"https://gist.github.com/{GID}",
            f"gist.github.com/someone/{GID}",
            f"https://gist.github.com/someone/{GID}#file-tgindex-json",
            f"https://gist.github.com/someone/{GID}/0123456789abcdef0123456789abcdef01234567",
            f"https://gist.githubusercontent.com/someone/{GID}/raw/abcdef/tgindex.json",
            f"https://api.github.com/gists/{GID}",
            f"  https://gist.github.com/someone/{GID}  ",
            f"HTTPS://GIST.GITHUB.COM/Someone/{GID.upper()}",
        ]
        for text in ok:
            with self.subTest(text=text):
                self.assertEqual(parse_gist_id(text), GID)

    def test_legacy_numeric_ids(self):
        self.assertEqual(parse_gist_id("https://gist.github.com/someone/1234567"), "1234567")
        self.assertEqual(parse_gist_id("https://api.github.com/gists/1234567"), "1234567")

    def test_rejects_other_hosts_and_junk(self):
        bad = [
            "",
            "   ",
            "hello",
            f"https://evil.example.com/{GID}",
            f"https://gist.github.com.evil.com/u/{GID}",
            f"https://gist.github.com@evil.com/u/{GID}",
            f"https://evil.com/?x=gist.github.com/u/{GID}",
            f"ftp://gist.github.com/u/{GID}",
            "https://gist.github.com/",
            "https://github.com/someone/repo",
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(GistError):
                parse_gist_id(text)


class FetchGistTests(unittest.TestCase):
    API = f"https://api.github.com/gists/{GID}"

    def test_prefers_tgindex_json_and_sends_headers(self):
        http = fake_http(
            {
                self.API: (
                    200,
                    gist_payload({"notes.md": "hi", "tgindex.json": '{"sources": [1]}', "a.json": "{}"}),
                    {},
                )
            }
        )
        raw, gid, name = run(fetch_gist_config(GID, token="tok", http_get=http))
        self.assertEqual((raw, gid, name), ({"sources": [1]}, GID, "tgindex.json"))
        url, headers = http.calls[0]
        self.assertEqual(url, self.API)
        self.assertEqual(headers["Authorization"], "Bearer tok")

    def test_no_auth_header_without_token(self):
        http = fake_http({self.API: (200, gist_payload({"x.json": "[]"}), {})})
        run(fetch_gist_config(GID, http_get=http))
        self.assertNotIn("Authorization", http.calls[0][1])

    def test_only_ever_requests_the_fixed_api_url(self):
        # Even if the pasted link carries a hostile query/fragment, we only hit the API url.
        http = fake_http({self.API: (200, gist_payload({"x.json": "[]"}), {})})
        run(fetch_gist_config(f"https://gist.github.com/u/{GID}?next=http://169.254.169.254/", http_get=http))
        self.assertEqual([c[0] for c in http.calls], [self.API])

    def test_single_non_json_file_is_used(self):
        http = fake_http({self.API: (200, gist_payload({"config": '{"layout": {"columns": 3}}'}), {})})
        raw, _, name = run(fetch_gist_config(GID, http_get=http))
        self.assertEqual((raw, name), ({"layout": {"columns": 3}}, "config"))

    def test_ambiguous_files_rejected(self):
        for files in (
            {"a.json": "{}", "b.json": "{}"},
            {"a.md": "x", "b.txt": "y"},
            {},
        ):
            http = fake_http({self.API: (200, gist_payload(files), {})})
            with self.subTest(files=list(files)), self.assertRaises(GistError):
                run(fetch_gist_config(GID, http_get=http))

    def test_http_errors_have_friendly_messages(self):
        cases = [
            (404, {}, "not found"),
            (401, {}, "GITHUB_TOKEN"),
            (403, {"x-ratelimit-remaining": "0"}, "rate limit"),
            (403, {}, "refused"),
            (500, {}, "HTTP 500"),
        ]
        for status, hdrs, needle in cases:
            http = fake_http({self.API: (status, b"{}", hdrs)})
            with self.subTest(status=status), self.assertRaises(GistError) as cm:
                run(fetch_gist_config(GID, http_get=http))
            self.assertIn(needle, str(cm.exception))

    def test_invalid_json_reports_location(self):
        http = fake_http({self.API: (200, gist_payload({"tgindex.json": '{"a": }'}), {})})
        with self.assertRaises(GistError) as cm:
            run(fetch_gist_config(GID, http_get=http))
        self.assertIn("not valid JSON", str(cm.exception))
        self.assertIn("line 1", str(cm.exception))

    def test_garbage_api_response(self):
        http = fake_http({self.API: (200, b"<html>", {})})
        with self.assertRaises(GistError):
            run(fetch_gist_config(GID, http_get=http))

    def test_oversized_file_rejected(self):
        big = json.dumps({"sources": [], "pad": "x" * (300 * 1024)})
        http = fake_http({self.API: (200, gist_payload({"tgindex.json": big}), {})})
        with self.assertRaises(GistError) as cm:
            run(fetch_gist_config(GID, http_get=http))
        self.assertIn("larger", str(cm.exception))

    def test_truncated_file_downloads_raw_url(self):
        raw_url = f"https://gist.githubusercontent.com/u/{GID}/raw/rev/tgindex.json"
        payload = {"files": {"tgindex.json": {"truncated": True, "content": "{", "raw_url": raw_url}}}
        http = fake_http({self.API: (200, payload, {}), raw_url: (200, b'{"sources": [5]}', {})})
        raw, _, _ = run(fetch_gist_config(GID, http_get=http))
        self.assertEqual(raw, {"sources": [5]})

    def test_raw_url_on_foreign_host_is_refused(self):
        payload = {"files": {"tgindex.json": {"truncated": True, "raw_url": "https://evil.example.com/x"}}}
        http = fake_http({self.API: (200, payload, {})})
        with self.assertRaises(GistError):
            run(fetch_gist_config(GID, http_get=http))
        self.assertEqual(len(http.calls), 1)  # never requested the foreign host


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "sub", "user_config.json")
        self.addCleanup(self.tmp.cleanup)

    def make(self, **kw):
        store = ConfigStore(self.path, **kw)
        run(store.startup(CATALOG))
        return store

    def test_default_shows_everything(self):
        s = self.make()
        self.assertFalse(s.customized)
        self.assertTrue(all(s.is_active(a) for a in CATALOG))
        self.assertFalse(s.is_active("nope"))
        self.assertEqual(len(s.editor_rows()), 3)

    def test_set_config_persists_and_reloads(self):
        s = self.make()
        missing = s.set_config(
            {"layout": {"columns": 3}, "sources": [-1003, {"id": "abc", "title": "Films"}, -42]},
            "manual",
        )
        self.assertEqual(missing, ["-42"])
        self.assertEqual([x["alias"] for x in s.active_sources], ["ghi", "abc"])
        self.assertFalse(s.is_active("def"))  # switched off => middleware will 404 it
        rows = s.editor_rows()
        self.assertEqual([(r["alias"], r["enabled"]) for r in rows],
                         [("ghi", True), ("abc", True), ("def", False)])

        s2 = self.make()  # "restart"
        self.assertTrue(s2.customized)
        self.assertEqual([x["title"] for x in s2.active_sources], ["Books", "Films"])
        self.assertEqual(s2.config["layout"]["columns"], 3)

    def test_saved_file_is_private(self):
        self.make().set_config({}, "manual")
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode & 0o077, 0)

    def test_invalid_config_leaves_state_untouched(self):
        s = self.make()
        s.set_config({"sources": [-1001]}, "manual")
        with self.assertRaises(ConfigError):
            s.set_config({"layout": {"columns": 99}}, "manual")
        self.assertEqual([x["alias"] for x in s.active_sources], ["abc"])

    def test_corrupt_file_falls_back_to_default(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{not json")
        s = self.make()
        self.assertFalse(s.customized)
        self.assertEqual(len(s.active_sources), 3)

    def test_unwritable_path_keeps_working_in_memory(self):
        blocker = os.path.join(self.tmp.name, "file")
        open(blocker, "w").close()
        s = ConfigStore(os.path.join(blocker, "cfg.json"))  # parent is a file
        run(s.startup(CATALOG))
        s.set_config({"sources": [-1001]}, "manual")
        self.assertIsNotNone(s.persist_error)
        self.assertEqual(len(s.active_sources), 1)

    def test_reset(self):
        s = self.make()
        s.set_config({"sources": [-1001]}, "manual")
        s.reset()
        self.assertFalse(s.customized)
        self.assertEqual(len(s.active_sources), 3)
        self.assertFalse(self.make().customized)  # reset survives restart

    def test_load_from_gist_then_manual_edit_keeps_link(self):
        api = f"https://api.github.com/gists/{GID}"
        http = fake_http({api: (200, gist_payload({"tgindex.json": json.dumps(
            {"layout": {"columns": 2, "rows": 2}, "sources": [-1002, -1001, 777]})}), {})})
        s = self.make(http_get=http)
        missing = run(s.load_from_gist(f"https://gist.github.com/me/{GID}"))
        self.assertEqual(missing, ["777"])
        self.assertEqual([x["alias"] for x in s.active_sources], ["def", "abc"])
        self.assertEqual(s.meta["origin"], "gist")
        self.assertEqual(s.meta["gist_url"], f"https://gist.github.com/{GID}")

        s.set_config({"sources": [-1001]}, "manual")
        self.assertEqual(s.meta["origin"], "manual")
        self.assertEqual(s.meta["gist_url"], f"https://gist.github.com/{GID}")

    def test_gist_with_invalid_config_names_the_file_and_changes_nothing(self):
        api = f"https://api.github.com/gists/{GID}"
        http = fake_http({api: (200, gist_payload({"tgindex.json": '{"layout": {"columns": 50}}'}), {})})
        s = self.make(http_get=http)
        with self.assertRaises(GistError) as cm:
            run(s.load_from_gist(GID))
        self.assertIn("tgindex.json", str(cm.exception))
        self.assertFalse(s.customized)

    def test_initial_gist_used_only_when_no_saved_config(self):
        api = f"https://api.github.com/gists/{GID}"
        http = fake_http({api: (200, gist_payload({"tgindex.json": '{"sources": [-1002]}'}), {})})
        s = self.make(http_get=http, initial_gist=GID)
        self.assertEqual([x["alias"] for x in s.active_sources], ["def"])
        n = len(http.calls)
        s2 = self.make(http_get=http, initial_gist=GID)  # saved file now exists
        self.assertEqual(len(http.calls), n)
        self.assertEqual([x["alias"] for x in s2.active_sources], ["def"])

    def test_initial_gist_failure_is_not_fatal(self):
        api = f"https://api.github.com/gists/{GID}"
        http = fake_http({api: (404, b"{}", {})})
        s = self.make(http_get=http, initial_gist=GID)
        self.assertEqual(len(s.active_sources), 3)

    def test_export_round_trips(self):
        s = self.make()
        s.set_config({"layout": {"columns": 4}, "sources": [{"id": -1002, "title": "Tunes"}, -1001]}, "manual")
        exported = json.loads(s.export_json())
        s2 = self.make()
        s2.reset()
        s2.set_config(exported, "manual")
        self.assertEqual([(x["alias"], x["title"]) for x in s2.active_sources],
                         [("def", "Tunes"), ("abc", "Movies")])
        self.assertEqual(s2.config["layout"]["columns"], 4)


if __name__ == "__main__":
    unittest.main()
