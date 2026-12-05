"""Window logic of the torrent source, tested with a fake backend (no libtorrent, no network)."""
import asyncio
import os
import shutil
import tempfile
import unittest

from app import torrent_stream as ts

P = 64 * 1024  # piece size used by the fake torrent


class FakeBackend:
    """A torrent of two files [junk | video | junk]; pieces 'arrive' when download() is called."""

    def __init__(self, base, video_pieces=400, lead=3, forget=True):
        self.piece_length = P
        self.file_offset = lead * P + 1234  # video does not start on a piece boundary
        self.file_size = video_pieces * P
        self.num_pieces = (self.file_offset + self.file_size) // P + 3
        self.file_path = "Show/video.mkv"
        self.file_path_abs = os.path.join(base, self.file_path)
        os.makedirs(os.path.dirname(self.file_path_abs), exist_ok=True)
        with open(self.file_path_abs, "wb") as f:
            f.truncate(self.file_size)
        self._have, self.prio, self.deadlines, self.forget = set(), {}, {}, forget
        self.content = bytes((i * 7 + 3) % 251 for i in range(P))  # periodic pattern, 1 piece long
        self.cleared = []

    def piece_size(self, i):
        return P

    def have(self, i):
        return i in self._have

    def set_priority(self, i, p):
        self.prio[i] = p

    def set_deadline(self, i, ms):
        self.deadlines[i] = ms

    def clear_piece(self, i):
        self.cleared.append(i)
        if self.forget:
            self._have.discard(i)

    def stats(self):
        return {"state": "downloading", "peers": 5, "down": 1000, "up": 0}

    async def close(self):
        pass

    # test helpers
    def expected(self, pos, n):
        out = bytearray()
        for k in range(pos, pos + n):
            out.append(self.content[(self.file_offset + k) % P])
        return bytes(out)

    def download(self, i):
        """Write the bytes of piece i that belong to the video file, mark the piece as had."""
        s = max(i * P, self.file_offset) - self.file_offset
        e = min(i * P + P, self.file_offset + self.file_size) - self.file_offset
        if e > s:
            with open(self.file_path_abs, "r+b") as f:
                f.seek(s)
                f.write(self.expected(s, e - s))
        self._have.add(i)


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class WindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tstest-", dir="/tmp")
        try:
            ts.check_punch_support(self.tmp)
        except ts.TorrentError as e:
            self.skipTest(str(e))
        cfg = ts.TorrentConfig(directory=self.tmp, ahead_mb=1, behind_mb=1, pin_mb=1, stall_timeout=3)
        self.b = FakeBackend(self.tmp)
        self.s = ts.TorrentSession(self.b, cfg, "t", self.tmp, "tok")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _feeder(self, loop_s=0.02):
        """Pretend swarm: download whatever has priority, nearest to the playhead first."""
        async def feed():
            while True:
                want = sorted((p for p, v in self.b.prio.items() if v > 0 and not self.b.have(p)),
                              key=lambda p: (abs(p - self.s.cursor)))
                for p in want[:4]:
                    self.b.download(p)
                await asyncio.sleep(loop_s)
        return asyncio.ensure_future(feed())

    def test_range_bytes_are_right_across_piece_edges(self):
        async def go():
            feeder = self._feeder()
            self.s.start()
            for pos, n in [(0, 10), (P - 5 + 1234 % P, 100), (self.s.size - 50, 50), (P * 5, P * 2 + 17)]:
                pos = min(pos, self.s.size - n)
                self.assertEqual(await self.s.read(pos, n), self.b.expected(pos, n))
            feeder.cancel()
            await self.s.close()
        run(go())

    def test_disk_stays_bounded_and_data_stays_correct(self):
        async def go():
            feeder = self._feeder()
            self.s.start()
            pos, chunk = 0, 256 * 1024
            peak = 0
            while pos < self.s.size:
                n = min(chunk, self.s.size - pos)
                self.assertEqual(await self.s.read(pos, n), self.b.expected(pos, n))
                pos += n
                if (pos // chunk) % 4 == 0:
                    await asyncio.sleep(0.6)  # let the maintenance loop run, like -re would
                    self.s._refresh()
                    peak = max(peak, self.s.disk_bytes)
            feeder.cancel()
            await self.s.close()
            return peak
        peak = run(go())
        total = self.s.size
        # window = pin(1MB)*2 + behind(1MB) + ahead(1MB) + slack; whole file is 25 MB
        self.assertLess(peak, 8 * 1024 * 1024, f"peak disk {peak} of {total}")
        self.assertTrue(self.s.punched, "nothing was ever deleted")

    def test_pinned_head_and_tail_never_deleted(self):
        async def go():
            feeder = self._feeder()
            self.s.start()
            pos = 0
            while pos < self.s.size:
                n = min(256 * 1024, self.s.size - pos)
                await self.s.read(pos, n)
                pos += n
                await asyncio.sleep(0.05)
            await asyncio.sleep(1)
            feeder.cancel()
            await self.s.close()
        run(go())
        for p in list(self.s.head) + list(self.s.tail):
            self.assertNotIn(p, self.s.punched)

    def test_seek_back_into_deleted_area_redownloads(self):
        async def go():
            feeder = self._feeder()
            self.s.start()
            pos = 0
            while pos < 15 * 1024 * 1024:
                n = 256 * 1024
                await self.s.read(pos, n)
                pos += n
                await asyncio.sleep(0.02)
            await asyncio.sleep(1)
            self.assertIn(self.s.first + 20, self.s.punched)
            got = await self.s.read(20 * P, 1000)  # deep inside the deleted region
            feeder.cancel()
            await self.s.close()
            return got
        got = run(go())
        self.assertEqual(got, self.b.expected(20 * P, 1000))
        self.assertTrue(self.b.cleared)

    def test_never_serves_zeros_if_backend_cannot_forget(self):
        self.b.forget = False

        async def go():
            feeder = self._feeder()
            self.s.start()
            pos = 0
            while pos < 15 * 1024 * 1024:
                await self.s.read(pos, 256 * 1024)
                pos += 256 * 1024
                await asyncio.sleep(0.02)
            await asyncio.sleep(1)
            with self.assertRaises(ts.TorrentError):
                await self.s.read(20 * P, 1000)
            feeder.cancel()
            await self.s.close()
        run(go())

    def test_read_times_out_without_peers(self):
        async def go():
            self.s.start()
            with self.assertRaises(ts.TorrentError):
                await self.s.read(0, 100)
            await self.s.close()
        run(go())


class FullModeTest(unittest.TestCase):
    """Download-first mode: no window, no deletion, every byte served from the finished file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tstest-", dir="/tmp")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_mode_keeps_everything_and_reads_correctly(self):
        async def go():
            b = FakeBackend(self.tmp)
            for i in range(b.num_pieces):
                b.download(i)
            sess = ts.TorrentSession(b, ts.TorrentConfig(directory=self.tmp), "t", self.tmp, "tok", full=True)
            sess.start()
            try:
                for pos in (0, 12345, b.file_size // 2, b.file_size - 5000):
                    n = 4000
                    self.assertEqual(await sess.read(pos, n), b.expected(pos, n))
                await asyncio.sleep(1.2)  # let the maintenance loop run a few times
                self.assertEqual(sess.punched, set())
                self.assertEqual(b.prio, {})  # nothing is prioritised or de-prioritised
                self.assertEqual(b.cleared, [])
                self.assertTrue(sess.info()["full"])
                self.assertEqual(sess.info()["buffer"], sess.size)
            finally:
                await sess.close()
        run(go())


class HelpersTest(unittest.TestCase):
    def test_pick_file(self):
        files = [("a/readme.txt", 10), ("a/ep1.mkv", 500), ("a/ep2.mkv", 700), ("a/sample.mkv", 5)]
        self.assertEqual(ts.pick_file(files), 2)
        self.assertEqual(ts.pick_file(files, "EP1"), 1)
        with self.assertRaises(ts.TorrentError):
            ts.pick_file(files, "nope")
        self.assertEqual(ts.pick_file([("x.bin", 5), ("y.bin", 9)]), 1)

    def test_parse_range(self):
        self.assertIsNone(ts.parse_range(None, 100))
        self.assertEqual(ts.parse_range("bytes=0-", 100), (0, 99))
        self.assertEqual(ts.parse_range("bytes=10-20", 100), (10, 20))
        self.assertEqual(ts.parse_range("bytes=90-500", 100), (90, 99))
        self.assertEqual(ts.parse_range("bytes=-10", 100), (90, 99))
        for bad in ("bytes=100-", "bytes=20-10", "bytes=-", "items=0-1", "bytes=-0"):
            with self.assertRaises(ValueError):
                ts.parse_range(bad, 100)

    def test_check_source(self):
        self.assertEqual(ts.check_source("magnet:?xt=urn:btih:abc123&dn=x")[0], "magnet")
        self.assertEqual(ts.check_source("https://x.org/a.torrent")[0], "url")
        for bad in ("", "ftp://x/a.torrent", "magnet:?dn=x", "file:///etc/passwd", "http://a b", None):
            with self.assertRaises(ts.TorrentError):
                ts.check_source(bad)


if __name__ == "__main__":
    unittest.main()


class TailTest(WindowTest):
    def test_tail_read_waits_for_late_pieces_instead_of_failing(self):
        """Regression: an MP4 index at the end must be served even if the tail arrives late."""
        async def go():
            async def slow_feed():
                await asyncio.sleep(1.0)  # the tail is found much later than the playhead
                while True:
                    want = sorted((p for p, v in self.b.prio.items() if v > 0 and not self.b.have(p)),
                                  key=lambda p: (0 if p in self.s.tail else 1, abs(p - self.s.cursor)))
                    for p in want[:4]:
                        self.b.download(p)
                    await asyncio.sleep(0.02)
            feeder = asyncio.ensure_future(slow_feed())
            self.s.start()
            n = 100 * 1024
            pos = self.s.size - n
            got = await self.s.read(pos, n)
            feeder.cancel()
            await self.s.close()
            return got
        got = run(go())
        self.assertEqual(got, self.b.expected(self.s.size - 100 * 1024, 100 * 1024))
