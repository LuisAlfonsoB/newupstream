"""Torrent source for Restream, built for a tiny disk.

A torrent is never downloaded as a whole. Only one video file of it is wanted, and only a
*window* of that file is kept:

        pinned head      deleted (hole)     keep-behind    playhead    ahead window     pinned tail
    [##########]  [................]  [##########] >|<  [##########...........]  [##########]

* the pieces just ahead of the playhead are downloaded first (libtorrent deadlines/priorities),
* pieces that were already read by ffmpeg are deleted from disk by punching holes in the
  sparse file (``fallocate(FALLOC_FL_PUNCH_HOLE)``), so disk use stays at roughly
  ``pin*2 + behind + ahead`` (about 150 MB with the defaults) whatever the torrent's size,
* the first and last few MB stay pinned, because MP4 ``moov`` atoms / MKV cues often live there
  and ffmpeg seeks to them while probing,
* ffmpeg reads the file through a loopback HTTP server with Range support (the same way the
  rclone source works), so nothing special is needed on the ffmpeg side.

Alternatively (``full=True``, the "download first" mode) the whole torrent is downloaded in
normal, non-sequential order *before* ffmpeg starts, the torrent keeps seeding at full speed
while it is restreamed, and everything is deleted when the stream ends. That needs disk for the
whole torrent, but it is much faster on poor swarms and gives back to the swarm.

Everything that touches libtorrent is in ``LibtorrentBackend``; ``TorrentSession`` (the window
logic) only needs the small interface of that class, so it is testable without libtorrent.
"""
import asyncio
import ctypes
import errno
import logging
import math
import mimetypes
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlsplit

from .rclone_manager import RcloneError

log = logging.getLogger(__name__)

MB = 1024 * 1024
VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".mpg", ".mpeg", ".flv", ".wmv")
CHUNK = 256 * 1024  # bytes handed to the HTTP response at a time
DEADLINE_PIECES = 12  # the next N pieces get time-critical (sequential) treatment
MAX_TORRENT_FILE = 8 * MB
PUNCH_BLOCK = 4096
MAX_REDIRECTS = 8
# Many trackers refuse clients that don't look like a browser.
TORRENT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"


class TorrentError(RcloneError):
    """A problem the user can fix. The message is safe to show."""


@dataclass
class TorrentConfig:
    directory: str = "/tmp/tgindex-torrents"
    ahead_mb: int = 64  # downloaded in advance of the playhead
    behind_mb: int = 32  # kept behind the playhead (ffmpeg re-reads a little after a reconnect)
    pin_mb: int = 8  # first and last N MB of the video file are never deleted
    max_up_kb: int = 32  # upload cap: deleted pieces can't be served to other peers
    port: int = 6881
    min_free_mb: int = 256  # refuse to start with less free disk than this
    metadata_timeout: int = 120
    stall_timeout: int = 300  # waiting this long for the bytes ffmpeg asked for fails the read
    max_sessions: int = 2
    seed_up_kb: int = 0  # upload cap in "download first" mode (0 = unlimited): the data is all there to share


# ------------------------------------------------------------------ helpers ---


def check_source(text: Any) -> Tuple[str, str]:
    """Return ``(kind, cleaned)`` where kind is ``magnet`` or ``url``."""
    if not isinstance(text, str):
        raise TorrentError("Enter a magnet link or the link of a .torrent file.")
    text = text.strip()
    if not text or len(text) > 8000 or any(c in text for c in "\r\n\x00 "):
        raise TorrentError("That isn't a valid magnet or .torrent link.")
    if text.lower().startswith("magnet:?"):
        if not re.search(r"xt=urn:bt(ih|mh):", text, re.I):
            raise TorrentError("The magnet link has no info-hash (xt=urn:btih:...).")
        return "magnet", text
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise TorrentError("Use a magnet: link or an http(s):// link to a .torrent file.")
    return "url", text


def may_be_torrent_link(url: str) -> bool:
    """Is a web link worth checking for a .torrent? (e.g. .../torrent.php?id=1, .../download.php?id=1)

    Deliberately narrow: other stream links aren't requested twice, as some work only once.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        return False
    path = parts.path.lower()
    if path.endswith(VIDEO_EXT + (".m3u8", ".mpd")):
        return False
    return "torrent" in path or path.rsplit("/", 1)[-1] in ("download.php", "dl.php")


def looks_like_torrent(data: bytes) -> bool:
    """A .torrent is a bencoded dictionary with an "info" entry, whatever its link looks like."""
    return data[:1] == b"d" and b"4:infod" in data


def magnet_label(text: str) -> str:
    m = re.search(r"[?&]dn=([^&]+)", text)
    if m:
        from urllib.parse import unquote_plus

        return "🧲 " + unquote_plus(m.group(1))[:80]
    m = re.search(r"urn:bt[im]h:([0-9a-zA-Z]+)", text)
    return "🧲 " + (m.group(1)[:12] + "…" if m else "torrent")


def pick_file(files: List[Tuple[str, int]], name_filter: str = "") -> int:
    """Index of the video to stream: filter match first, then the largest video, then the largest file."""
    name_filter = (name_filter or "").strip().lower()
    idx = range(len(files))
    cands = [i for i in idx if name_filter in files[i][0].lower()] if name_filter else list(idx)
    if not cands:
        raise TorrentError(f'No file in the torrent contains "{name_filter}".')
    vids = [i for i in cands if files[i][0].lower().endswith(VIDEO_EXT)]
    pool = vids or cands
    return max(pool, key=lambda i: files[i][1])


def parse_range(header: Optional[str], size: int) -> Optional[Tuple[int, int]]:
    """``(start, end)`` inclusive, or None for no Range header. Raises ValueError if unsatisfiable."""
    if not header:
        return None
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        raise ValueError("bad range")
    if not m.group(1):  # suffix: last N bytes
        n = int(m.group(2))
        if n <= 0:
            raise ValueError("bad range")
        return max(0, size - n), size - 1
    start = int(m.group(1))
    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    if start >= size or end < start:
        raise ValueError("bad range")
    return start, end


# --------------------------------------------------------------- hole punch ---

_FALLOC_KEEP_SIZE, _FALLOC_PUNCH_HOLE = 1, 2
_libc: Optional[ctypes.CDLL] = None


def _libc_fallocate():
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
        _libc.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]
        _libc.fallocate.restype = ctypes.c_int
    return _libc.fallocate


def punch_hole(path: str, start: int, end: int) -> None:
    """Free the disk blocks of ``path[start:end]`` (file size unchanged, reads return zeros).

    The range is shrunk to whole blocks, so partial blocks at the edges stay. Missing file = nothing to do.
    """
    s = -(-start // PUNCH_BLOCK) * PUNCH_BLOCK
    e = end // PUNCH_BLOCK * PUNCH_BLOCK
    if e <= s:
        return
    try:
        fd = os.open(path, os.O_WRONLY)
    except FileNotFoundError:
        return
    try:
        if _libc_fallocate()(fd, _FALLOC_PUNCH_HOLE | _FALLOC_KEEP_SIZE, s, e - s) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), path)
    finally:
        os.close(fd)


def check_punch_support(directory: str) -> None:
    """Fail early, with a useful message, if this platform/filesystem can't free blocks in place."""
    os.makedirs(directory, exist_ok=True)
    probe = os.path.join(directory, f".probe-{secrets.token_hex(4)}")
    try:
        with open(probe, "wb") as f:
            f.write(b"\1" * (PUNCH_BLOCK * 4))
        punch_hole(probe, 0, PUNCH_BLOCK * 4)
    except (OSError, AttributeError) as e:
        if isinstance(e, AttributeError) or getattr(e, "errno", None) in (errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
            raise TorrentError(
                "Torrent streaming needs Linux and a filesystem that can free space inside a file "
                "(ext4, xfs, btrfs, tmpfs). This one can't, so the torrent would fill the disk.", 500)
        raise TorrentError(f"Can't write in the torrent folder ({e.strerror or e}).", 500)
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass


# ---------------------------------------------------------- window logic ---


class TorrentSession:
    """One torrent file being streamed through a sliding window (see the module docstring).

    ``backend`` needs: ``piece_length``, ``num_pieces``, ``piece_size(i)``, ``file_path``,
    ``file_offset`` / ``file_size`` (of the chosen file, inside the torrent), ``have(i)``,
    ``set_priority(i, p)``, ``set_deadline(i, ms)``, ``clear_piece(i)``, ``stats()``, ``close()``.
    """

    def __init__(self, backend, cfg: TorrentConfig, title: str, directory: str, token: str, full: bool = False):
        self.full = full  # whole torrent already on disk: no window, nothing is deleted while streaming
        self.b = backend
        self.cfg = cfg
        self.title = title
        self.dir = directory
        self.token = token
        self.url = ""
        self.size: int = backend.file_size
        self.name = os.path.basename(backend.file_path)
        self.P: int = backend.piece_length
        self.first = backend.file_offset // self.P
        self.last = (backend.file_offset + self.size - 1) // self.P
        self.ahead_n = max(2, math.ceil(cfg.ahead_mb * MB / self.P))
        self.behind_n = max(1, math.ceil(cfg.behind_mb * MB / self.P))
        pin_n = max(1, math.ceil(cfg.pin_mb * MB / self.P))
        self.head = range(self.first, min(self.last, self.first + pin_n - 1) + 1)
        self.tail = range(max(self.first, self.last - pin_n + 1), self.last + 1)
        self.cursor = self.first
        self.punched: set = set()
        self.closed = False
        self.last_read = time.time()
        self.stats: Dict[str, Any] = {}
        self.disk_bytes = 0
        self.buffer_bytes = 0
        self._active: Dict[int, int] = {}  # piece -> priority currently set (non-zero only)
        self._deadlined: set = set()
        self._urgent: set = set()
        self._scan_from = self.first
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None

    # -- bookkeeping
    def pinned(self, p: int) -> bool:
        return p in self.head or p in self.tail

    def _file_range(self, p: int) -> Tuple[int, int]:
        """Byte range of piece ``p`` relative to the start of the chosen file."""
        off = self.b.file_offset
        s = max(p * self.P, off) - off
        e = min(p * self.P + self.b.piece_size(p), off + self.size) - off
        return s, e

    def _urgent_pieces(self, pieces) -> None:
        """Give these pieces top priority and a deadline now (libtorrent honours deadlines over
        sequential order), so a read near the end of the file never waits behind the playhead."""
        for p in pieces:
            if p in self._urgent or self.b.have(p):
                continue
            self.b.set_priority(p, 7)
            self.b.set_deadline(p, 500)
            self._urgent.add(p)
        self._urgent = {p for p in self._urgent if not self.b.have(p)}

    def start(self) -> None:
        if self.full:
            self._task = asyncio.ensure_future(self._loop())
            return
        # The MP4 index (moov) or MKV cues often sit at the end: fetch the pinned ends first.
        self._urgent_pieces(list(self.head) + list(self.tail))
        self._prioritize()
        self._task = asyncio.ensure_future(self._loop())

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        try:
            await self.b.close()
        except Exception:
            log.exception("closing torrent backend")
        shutil.rmtree(self.dir, ignore_errors=True)

    # -- what to download
    def _prioritize(self) -> None:
        cur = min(max(self.cursor, self.first), self.last)
        hi = min(self.last, cur + self.ahead_n)
        want: Dict[int, int] = {}
        for p in list(self.head) + list(self.tail):
            if p not in self.punched:
                want[p] = 7
        for p in range(cur, hi + 1):
            if p in self.punched:
                continue
            want[p] = 7 if p - cur < DEADLINE_PIECES else 4
        for p in [p for p in self._active if p not in want]:
            self.b.set_priority(p, 0)
            del self._active[p]
            self._deadlined.discard(p)
        for p, v in want.items():
            if self._active.get(p) != v:
                self.b.set_priority(p, v)
                self._active[p] = v
        for p in range(cur, min(hi, cur + DEADLINE_PIECES) + 1):
            if p not in self._deadlined and p not in self.punched and not self.b.have(p):
                self.b.set_deadline(p, (p - cur + 1) * 400)
                self._deadlined.add(p)
        self._deadlined = {p for p in self._deadlined if not self.b.have(p)}

    # -- what to delete
    async def _reclaim(self) -> None:
        async with self._lock:
            limit = self.cursor - self.behind_n  # pieces strictly below this are finished with
            todo = []
            for p in range(self._scan_from, min(limit, self.last + 1)):
                if p >= self.first and not self.pinned(p) and p not in self.punched and self.b.have(p):
                    todo.append(p)
            if limit > self._scan_from:
                self._scan_from = limit
            if not todo:
                return
            path = self.b.file_path_abs

            def work() -> None:
                for p in todo:
                    s, e = self._file_range(p)
                    punch_hole(path, s, e)

            await asyncio.to_thread(work)
            self.punched.update(todo)

    async def _revive(self, p: int) -> None:
        """A deleted piece is needed again (seek backwards): make the torrent download it again."""
        async with self._lock:
            if p not in self.punched:
                return
            self.b.clear_piece(p)
            if self.b.have(p):  # the backend refused to forget it: we would serve zeros
                raise TorrentError("This torrent can't re-download a part that was already streamed.", 500)
            self.punched.discard(p)
            self._scan_from = min(self._scan_from, p)
            self._active.pop(p, None)

    # -- reading
    async def read(self, pos: int, n: int) -> bytes:
        n = min(n, self.size - pos)
        if n <= 0:
            return b""
        off = self.b.file_offset
        p0, p1 = (off + pos) // self.P, (off + pos + n - 1) // self.P
        pieces = range(p0, p1 + 1)
        if self.full:
            return await self._read_full(pos, n, pieces)
        if not all(self.pinned(p) for p in pieces):
            self.cursor = p0  # the playhead follows whoever reads the body of the file
        self.last_read = time.time()
        for p in pieces:
            if p in self.punched:
                await self._revive(p)
        self._urgent_pieces(pieces)
        self._prioritize()
        deadline = time.monotonic() + self.cfg.stall_timeout
        while True:
            if self.closed:
                raise TorrentError("The torrent was stopped.")
            if all(self.b.have(p) and p not in self.punched for p in pieces):
                break
            if time.monotonic() > deadline:
                raise TorrentError("Timed out waiting for the torrent (no peers or no seeders?). Check that port 6881 is reachable.", 504)
            await asyncio.sleep(0.1)
            for p in pieces:  # a deletion may have raced with this read
                if p in self.punched:
                    await self._revive(p)

        path = self.b.file_path_abs

        def read_file() -> bytes:
            with open(path, "rb") as f:
                f.seek(pos)
                return f.read(n)

        data = await asyncio.to_thread(read_file)
        if len(data) != n:
            raise TorrentError("The downloaded file is shorter than expected.", 500)
        return data

    async def _read_full(self, pos: int, n: int, pieces) -> bytes:
        self.last_read = time.time()
        deadline = time.monotonic() + self.cfg.stall_timeout
        while not all(self.b.have(p) for p in pieces):  # only if the files were changed under us
            if self.closed:
                raise TorrentError("The torrent was stopped.")
            if time.monotonic() > deadline:
                raise TorrentError("The downloaded torrent is incomplete.", 500)
            await asyncio.sleep(0.1)
        path = self.b.file_path_abs

        def read_file() -> bytes:
            with open(path, "rb") as f:
                f.seek(pos)
                return f.read(n)

        data = await asyncio.to_thread(read_file)
        if len(data) != n:
            raise TorrentError("The downloaded file is shorter than expected.", 500)
        return data

    # -- background loop
    async def _loop(self) -> None:
        while not self.closed:
            try:
                if not self.full:
                    self._prioritize()
                    await self._reclaim()
                self._refresh()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("torrent maintenance failed")
            await asyncio.sleep(0.5)

    def _refresh(self) -> None:
        self.stats = self.b.stats()
        cur = min(max(self.cursor, self.first), self.last)
        hi = min(self.last, cur + self.ahead_n)
        have = sum(1 for p in range(cur, hi + 1) if p not in self.punched and self.b.have(p))
        self.buffer_bytes = self.size if self.full else have * self.P
        try:
            self.disk_bytes = os.stat(self.b.file_path_abs).st_blocks * 512
        except OSError:
            self.disk_bytes = 0

    def info(self) -> Dict[str, Any]:
        s = self.stats or {}
        return {
            "name": self.title, "file": self.name, "size": self.size, "state": s.get("state", ""),
            "peers": s.get("peers", 0), "down": s.get("down", 0), "up": s.get("up", 0),
            "buffer": self.buffer_bytes, "ahead": self.ahead_n * self.P, "disk": self.disk_bytes,
            "full": self.full,
        }


# ------------------------------------------------------------- libtorrent ---


class LibtorrentBackend:
    """The only place that talks to libtorrent."""

    def __init__(self, lt, ses, handle, ti, save_path: str, file_index: int):
        self.lt, self.ses, self.h, self.ti = lt, ses, handle, ti
        fs = ti.files()
        self.piece_length = ti.piece_length()
        self.num_pieces = ti.num_pieces()
        self.file_index = file_index
        self.file_offset = fs.file_offset(file_index)
        self.file_size = fs.file_size(file_index)
        self.file_path = fs.file_path(file_index)
        self.file_path_abs = os.path.join(save_path, self.file_path)

    def piece_size(self, i: int) -> int:
        return self.ti.piece_size(i)

    def have(self, i: int) -> bool:
        return bool(self.h.have_piece(i))

    def set_priority(self, i: int, prio: int) -> None:
        self.h.piece_priority(i, prio)

    def set_deadline(self, i: int, ms: int) -> None:
        self.h.set_piece_deadline(i, ms)

    def clear_piece(self, i: int) -> None:
        self.h.clear_piece(i)

    def stats(self) -> Dict[str, Any]:
        st = self.h.status()
        return {"state": str(st.state).rsplit(".", 1)[-1], "peers": st.num_peers,
                "down": st.download_rate, "up": st.upload_rate}

    def progress(self) -> Dict[str, Any]:
        """Whole-torrent download progress (for the "download first" mode)."""
        st = self.h.status()
        return {"done": int(st.total_wanted_done), "total": int(st.total_wanted), "finished": bool(st.is_finished),
                "peers": st.num_peers, "down": st.download_rate}

    async def close(self) -> None:
        try:
            self.ses.remove_torrent(self.h, self.lt.session.delete_files)
        except Exception:
            log.exception("remove_torrent")


# ----------------------------------------------------------------- fetching ---


async def fetch_torrent(url: str, allow_private: bool = False,
                        headers_for: Callable[[str], Dict[str, str]] = lambda u: {}) -> Tuple[str, Any]:
    """Get what a web link points to: ``("data", bytes)`` of a .torrent, or ``("magnet", link)``.

    Redirects are followed one by one, so every address passes the same safety check and
    ``headers_for`` decides what each one receives. Site cookies set on the way are kept.
    """
    import aiohttp

    from .restream import _check_host  # same safety checks as every other source

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as s:
            for _ in range(MAX_REDIRECTS + 1):
                await _check_host(urlsplit(url).hostname or "", allow_private)
                headers = {"User-Agent": TORRENT_UA, "Accept": "application/x-bittorrent,*/*", **headers_for(url)}
                async with s.get(url, headers=headers, allow_redirects=False) as r:
                    if r.status in (301, 302, 303, 307, 308):
                        target = r.headers.get("Location", "").strip()
                        if target.lower().startswith("magnet:"):
                            return check_source(target)
                        url = urljoin(url, target)
                        if not target or urlsplit(url).scheme.lower() not in ("http", "https"):
                            raise TorrentError("The torrent link redirects to an address that can't be used.")
                        continue
                    if r.status != 200:
                        raise TorrentError(f"The torrent link answered {r.status}.")
                    data = bytearray()
                    async for chunk in r.content.iter_chunked(64 * 1024):
                        data += chunk
                        if data[:1] != b"d":
                            break  # not bencoded: don't keep reading (it could be an endless stream)
                        if len(data) > MAX_TORRENT_FILE:
                            raise TorrentError("That .torrent file is too big.")
                    body = bytes(data)
                    if looks_like_torrent(body):
                        return "data", body
                    if body.lstrip()[:8].lower() == b"magnet:?":
                        return check_source(body.decode("utf-8", "replace").strip())
                    raise TorrentError("That link didn't return a .torrent file. The site may need you to log in: "
                                       "save its cookies in the Restream tab and try again.")
            raise TorrentError("The torrent link redirects too many times.")
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise TorrentError("Couldn't download the .torrent file.")


# ---------------------------------------------------------------- service ---


class TorrentService:
    """Owns the libtorrent session and the loopback HTTP server ffmpeg reads from."""

    def __init__(self, cfg: Optional[TorrentConfig] = None):
        self.cfg = cfg or TorrentConfig()
        self.sessions: Dict[str, TorrentSession] = {}
        self._lt = None
        self._ses = None
        self._runner = None
        self._port = 0
        self._opening = 0  # torrents still downloading before their stream starts (full mode)

    @property
    def available(self) -> bool:
        try:
            import libtorrent  # noqa: F401
            return True
        except ImportError:
            return False

    def _libtorrent(self):
        if self._lt is None:
            try:
                import libtorrent as lt
            except ImportError:
                raise TorrentError("Torrent support needs the 'libtorrent' Python package (pip install libtorrent).", 500)
            self._lt = lt
        return self._lt

    def _session(self):
        if self._ses is None:
            lt = self._libtorrent()
            p = self.cfg.port
            self._ses = lt.session({
                "listen_interfaces": f"0.0.0.0:{p},[::]:{p}",
                "enable_dht": True, "enable_lsd": False, "enable_upnp": False, "enable_natpmp": False,
                "dht_bootstrap_nodes": "router.bittorrent.com:6881,dht.transmissionbt.com:6881,router.utorrent.com:6881",
                "alert_mask": 0, "connections_limit": 200, "announce_to_all_trackers": True,
            })
        return self._ses

    async def _server(self) -> int:
        if self._runner is None:
            from aiohttp import web

            app = web.Application()
            app.router.add_route("*", "/t/{token}/{name}", self._handle)
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            self._port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
            self._runner = runner
        return self._port

    # -- the HTTP side
    async def _handle(self, req):
        from aiohttp import web

        sess = self.sessions.get(req.match_info["token"])
        if sess is None or sess.closed:
            raise web.HTTPNotFound()
        if req.method not in ("GET", "HEAD"):
            raise web.HTTPMethodNotAllowed(req.method, ["GET", "HEAD"])
        try:
            rng = parse_range(req.headers.get("Range"), sess.size)
        except ValueError:
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{sess.size}"})
        start, end = rng if rng else (0, sess.size - 1)
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Content-Type": mimetypes.guess_type(sess.name)[0] or "application/octet-stream",
        }
        if rng:
            headers["Content-Range"] = f"bytes {start}-{end}/{sess.size}"
        resp = web.StreamResponse(status=206 if rng else 200, headers=headers)
        await resp.prepare(req)
        if req.method == "HEAD":
            return resp
        pos = start
        try:
            while pos <= end:
                data = await sess.read(pos, min(CHUNK, end - pos + 1))
                await resp.write(data)
                pos += len(data)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            raise
        except TorrentError as e:
            log.warning("torrent read failed at %s: %s", pos, e.message)
            if req.transport:
                req.transport.close()  # a short body makes ffmpeg reconnect/fail instead of hanging
        return resp

    # -- opening a torrent
    async def open(self, source: str, name_filter: str = "", *, progress: Callable[[str], None] = lambda s: None,
                   should_stop: Callable[[], bool] = lambda: False, allow_private: bool = False,
                   full: bool = False, headers_for: Callable[[str], Dict[str, str]] = lambda u: {},
                   fetched: Optional[Tuple[str, Any]] = None) -> TorrentSession:
        kind, source = check_source(source)
        if len([s for s in self.sessions.values() if not s.closed]) + self._opening >= self.cfg.max_sessions:
            raise TorrentError(f"{self.cfg.max_sessions} torrents are already streaming.", 409)
        lt = self._libtorrent()
        token = secrets.token_urlsafe(16)
        directory = os.path.join(self.cfg.directory, secrets.token_hex(6))
        check_punch_support(self.cfg.directory)
        os.makedirs(directory, exist_ok=True)
        free = shutil.disk_usage(directory).free
        if free < self.cfg.min_free_mb * MB:
            shutil.rmtree(directory, ignore_errors=True)
            raise TorrentError(f"Not enough free disk ({free // MB} MB; at least {self.cfg.min_free_mb} MB needed).", 507)

        ses = self._session()
        handle = None
        sess: Optional[TorrentSession] = None
        self._opening += 1
        try:
            data = None
            if kind == "url":
                kind, found = fetched or await fetch_torrent(source, allow_private, headers_for)
                if kind == "magnet":
                    source = found
                else:
                    data = found
            if data is None:
                params = lt.parse_magnet_uri(source)
            else:
                params = lt.add_torrent_params()
                try:
                    params.ti = lt.torrent_info(lt.bdecode(data))
                except Exception:
                    raise TorrentError("That .torrent file is damaged or not supported.")
            params.save_path = directory
            params.storage_mode = lt.storage_mode_t.storage_mode_sparse
            params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
            if full:
                params.flags &= ~lt.torrent_flags.sequential_download  # rarest-first: fastest for a whole download
            else:
                params.flags |= lt.torrent_flags.sequential_download
            handle = ses.add_torrent(params)

            progress("Fetching torrent metadata…")
            t0 = time.monotonic()
            while not handle.status().has_metadata:
                if should_stop():
                    raise TorrentError("Stopped.")
                waited = time.monotonic() - t0
                if waited > self.cfg.metadata_timeout:
                    raise TorrentError("Couldn't get the torrent's file list (no peers found). Check the magnet link.", 504)
                progress(f"Fetching torrent metadata… {int(waited)} s · {handle.status().num_peers} peers")
                await asyncio.sleep(0.25)

            ti = handle.torrent_file()
            fs = ti.files()
            files = [(fs.file_path(i), fs.file_size(i)) for i in range(fs.num_files())]
            idx = pick_file(files, name_filter)
            if full:
                # Everything is wanted, in any order; it needs room for the whole torrent.
                total = sum(sz for _, sz in files)
                free = shutil.disk_usage(directory).free
                if free < total + self.cfg.min_free_mb * MB:
                    raise TorrentError(
                        f"The torrent is {total // MB} MB but only {free // MB} MB of disk is free "
                        f"(plus {self.cfg.min_free_mb} MB margin). Turn off \"download first\" to stream it "
                        "with a small window instead.", 507)
                handle.prioritize_files([1] * len(files))
                handle.set_upload_limit(self.cfg.seed_up_kb * 1024 if self.cfg.seed_up_kb > 0 else -1)
            else:
                # Only the chosen file; then stop everything, the session decides piece by piece.
                handle.prioritize_files([1 if i == idx else 0 for i in range(len(files))])
                handle.prioritize_pieces([0] * ti.num_pieces())
                handle.set_upload_limit(max(1, self.cfg.max_up_kb) * 1024)

            backend = LibtorrentBackend(lt, ses, handle, ti, directory, idx)
            if full:
                await self._download_all(backend, progress, should_stop)
            title = ti.name() or magnet_label(source)
            sess = TorrentSession(backend, self.cfg, title, directory, token, full=full)
            port = await self._server()
            sess.url = f"http://127.0.0.1:{port}/t/{token}/{quote(sess.name)}"
            self.sessions[token] = sess
            sess.start()
            return sess
        except BaseException:
            if sess is None:
                if handle is not None:
                    try:
                        ses.remove_torrent(handle, lt.session.delete_files)
                    except Exception:
                        pass
                shutil.rmtree(directory, ignore_errors=True)
            else:
                self.sessions.pop(token, None)
                await sess.close()
            raise
        finally:
            self._opening -= 1

    async def _download_all(self, backend: "LibtorrentBackend", progress: Callable[[str], None],
                            should_stop: Callable[[], bool]) -> None:
        """Wait until every byte is on disk (the torrent then seeds while it is restreamed)."""
        last_done, last_change = -1, time.monotonic()
        while True:
            if should_stop():
                raise TorrentError("Stopped.")
            pr = backend.progress()
            if pr["finished"] or (pr["total"] and pr["done"] >= pr["total"]):
                return
            now = time.monotonic()
            if pr["done"] != last_done:
                last_done, last_change = pr["done"], now
            elif now - last_change > self.cfg.stall_timeout:
                raise TorrentError("The download stalled (no peers or no seeders?). Check that port 6881 is reachable.", 504)
            pct = 100 * pr["done"] / pr["total"] if pr["total"] else 0
            progress(f"Downloading the whole torrent… {pct:.1f}% · {pr['done'] // MB} of {pr['total'] // MB} MB · "
                     f"{pr['down'] // 1024} KB/s · {pr['peers']} peers")
            await asyncio.sleep(0.5)

    async def release(self, sess: TorrentSession) -> None:
        self.sessions.pop(sess.token, None)
        await sess.close()

    async def shutdown(self) -> None:
        for s in list(self.sessions.values()):
            await self.release(s)
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        self._ses = None
        shutil.rmtree(self.cfg.directory, ignore_errors=True)

    def cleanup_stale(self) -> None:
        """The folder is temporary by design: whatever a crashed run left is garbage."""
        shutil.rmtree(self.cfg.directory, ignore_errors=True)
