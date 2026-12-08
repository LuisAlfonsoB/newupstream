"""Restream: pull a stream/video URL and push it, unchanged, into an RTMP(S) server.

It is the same as typing by hand

    ffmpeg -re -i SOURCE -map 0:v:0? -map 0:a:0? -c copy -f flv -flvflags no_duration_filesize rtmp://server/app/key

Video and audio are copied as they are (nothing is re-encoded), so it costs almost no CPU. Only
the first video and first audio track are sent (RTMP/FLV can't carry subtitles or data tracks).

Safety: ffmpeg is started with an argument list (no shell), only a few URL schemes are accepted,
the source can't point at this machine itself, and the stream key is hidden in everything shown.
"""
import asyncio
import collections
import ipaddress
import logging
import os
import re
import secrets
import shutil
import socket
import time
from typing import Any, Deque, Dict, List, Optional
from urllib.parse import urlsplit

from .rclone_manager import RcloneError, _child_env
from .restream_cookies import CookieStore, ffmpeg_cookie_arg
from .torrent_stream import (TorrentError, TorrentService, TorrentSession, check_source, fetch_torrent,
                             magnet_label, may_be_torrent_link)

log = logging.getLogger(__name__)

SOURCE_SCHEMES = ("http", "https", "rtmp", "rtmps", "rtsp", "srt")
TARGET_SCHEMES = ("rtmp", "rtmps")
PROTOCOL_WHITELIST = "http,https,tcp,tls,rtmp,rtmps,rtsp,rtp,udp,srt,crypto"
START_TIMEOUT = 45  # no data reached the server by then -> give up
STALL_TIMEOUT = 60  # no progress for this long mid-stream -> restart/fail
TORRENT_START_TIMEOUT = 420  # finding peers and buffering the first MB takes longer
TORRENT_STALL_TIMEOUT = 300
RETRY_DELAY = 5
MAX_RETRIES = 30
KEEP_FINISHED = 20
DEFAULT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"


class RestreamError(RcloneError):
    """A problem the user can fix. The message is safe to show."""


# ------------------------------------------------------------------ checks ---


def _is_blocked_ip(ip: "ipaddress._BaseAddress") -> bool:
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast


async def _check_host(host: str, allow_private: bool) -> None:
    if allow_private:
        return
    if not host:
        raise RestreamError("The address has no server name.")
    if host.lower() in ("localhost", "localhost.localdomain"):
        raise RestreamError("Addresses on this server itself aren't allowed.")
    try:
        infos = await asyncio.get_event_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise RestreamError(f"Can't find the server {host}.")
    for info in infos:
        try:
            if _is_blocked_ip(ipaddress.ip_address(info[4][0].split("%")[0])):
                raise RestreamError("Addresses on this server itself aren't allowed.")
        except ValueError:
            continue


def clean_url(url: Any, schemes: tuple, what: str) -> str:
    if not isinstance(url, str):
        raise RestreamError(f"Enter the {what}.")
    url = url.strip()
    if not url or len(url) > 4000 or any(c in url for c in "\r\n\x00 "):
        raise RestreamError(f"The {what} isn't a valid address.")
    parts = urlsplit(url)
    if parts.scheme.lower() not in schemes or not parts.hostname:
        raise RestreamError(f"The {what} must start with " + ", ".join(s + "://" for s in schemes) + ".")
    return url


def build_target(url: str, key: str) -> str:
    url = clean_url(url, TARGET_SCHEMES, "RTMP address")
    key = (key or "").strip().strip("/")
    if any(c in key for c in "\r\n\x00 "):
        raise RestreamError("The stream key can't contain spaces.")
    path_ok = len([s for s in urlsplit(url).path.split("/") if s]) >= 1
    if not path_ok and not key:
        raise RestreamError("The address needs an application name (rtmp://server/app) and usually a stream key.")
    return url.rstrip("/") + "/" + key if key else url


def mask_url(url: str) -> str:
    """Source URL without its query string (it often holds a signed token)."""
    p = urlsplit(url)
    return f"{p.scheme}://{p.hostname}{':' + str(p.port) if p.port else ''}{p.path}" + ("?…" if p.query else "")


def mask_target(target: str) -> str:
    p = urlsplit(target)
    segs = [s for s in p.path.split("/") if s]
    if len(segs) >= 2:
        return f"{p.scheme}://{p.netloc}/{'/'.join(segs[:-1])}/••••"
    return f"{p.scheme}://{p.netloc}/{segs[0] if segs else ''}"


def clean_proxy(text: Any) -> str:
    """``http://[user:pass@]host:port`` (ffmpeg only speaks HTTP proxies; HTTPS links go through CONNECT)."""
    if not text:
        return ""
    if not isinstance(text, str) or len(text) > 500 or any(c in text for c in "\r\n\x00 "):
        raise RestreamError("The proxy address isn't valid.")
    p = urlsplit(text.strip())
    try:
        port = p.port
    except ValueError:
        port = None
    if p.scheme.lower() != "http" or not p.hostname or not port:
        raise RestreamError("Write the proxy as http://host:port (or http://user:password@host:port).")
    return text.strip()


def parse_headers(text: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not text:
        return out
    if not isinstance(text, str) or len(text) > 4000:
        raise RestreamError("The HTTP headers are too long.")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        name, sep, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z0-9-]{1,40}", name) or "\x00" in value:
            raise RestreamError('Write each header as "Name: value", one per line.')
        out[name] = value
        if len(out) > 10:
            raise RestreamError("At most 10 headers.")
    return out


def build_args(ffmpeg: str, src: str, target: str, *, headers: Dict[str, str], realtime: bool,
               loop: bool, reconnect: bool, aac: bool, start_at: float = 0.0, cookies: str = "",
               proxy: str = "") -> List[str]:
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "warning", "-progress", "pipe:1", "-nostats"]
    if realtime:
        args.append("-re")
    if loop:
        args += ["-stream_loop", "-1"]
    scheme = urlsplit(src).scheme.lower()
    args += ["-protocol_whitelist", PROTOCOL_WHITELIST]
    if scheme in ("http", "https"):
        if reconnect:
            args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        h = {"User-Agent": DEFAULT_UA, **headers}
        ua = next((k for k in h if k.lower() == "user-agent" and k != "User-Agent"), None)
        if ua:
            h.pop("User-Agent", None)
        if cookies and proxy:
            # Through a proxy ffmpeg matches -cookies against the absolute URL and sends nothing,
            # so the cookies go out as a plain header instead (same effect, sent to every request).
            pairs = "; ".join(line.split(";", 1)[0] for line in cookies.split("\n"))
            old = next((k for k in h if k.lower() == "cookie"), None)
            h["Cookie"] = (h.pop(old) + "; " if old else "") + pairs
            cookies = ""
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in h.items())]
        if cookies:
            args += ["-cookies", cookies]
        if proxy:
            args += ["-http_proxy", proxy]
    elif scheme == "rtsp":
        args += ["-rtsp_transport", "tcp"]
    if start_at > 0:  # resuming a torrent after a break: continue near where the last run stopped
        args += ["-ss", f"{start_at:.2f}"]
    args += ["-i", src, "-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy"]
    args += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"] if aac else ["-c:a", "copy"]
    args += ["-f", "flv", "-flvflags", "no_duration_filesize", target]
    return args


# -------------------------------------------------------------------- tasks ---


class Task:
    def __init__(self, label: str, target_label: str, options: Dict[str, Any]):
        self.id = secrets.token_hex(4)
        self.label = label
        self.target_label = target_label
        self.options = options
        self.status = "starting"  # starting | live | retrying | ended | failed | stopped
        self.stage = "Starting…"
        self.pos = 0.0
        self.cookie_arg = ""  # value for ffmpeg -cookies (never shown)
        self.proxy = ""
        self.base_pos = 0.0  # torrents: seconds already sent before the current ffmpeg run
        self.torrent: Optional[TorrentSession] = None
        self.speed = ""
        self.kbps = 0.0
        self.started = time.time()
        self.ended: Optional[float] = None
        self.error = ""
        self.attempts = 1
        self.ever_live = False
        self.log: Deque[str] = collections.deque(maxlen=40)
        self.stop_requested = False
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.runner: Optional[asyncio.Task] = None
        self.secrets: List[tuple] = []  # (real text, shown text)

    def mask(self, text: str) -> str:
        for real, shown in self.secrets:
            if real:
                text = text.replace(real, shown)
        return text

    def public(self) -> Dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "target": self.target_label, "status": self.status,
            "stage": self.stage, "pos": self.pos, "speed": self.speed, "kbps": self.kbps,
            "started": self.started, "ended": self.ended, "error": self.error,
            "attempts": self.attempts, "log": list(self.log)[-12:],
            "torrent": self.torrent.info() if self.torrent else None,
            "cookies": bool(self.cookie_arg), "proxy": bool(self.proxy),
            "options": {k: self.options[k] for k in ("realtime", "loop", "reconnect", "aac", "retry")},
        }


class RestreamManager:
    def __init__(self, rclone=None, ffmpeg: Optional[str] = None, max_streams: int = 2,
                 allow_private: bool = False, torrents: Optional[TorrentService] = None,
                 cookies: Optional[CookieStore] = None, browser: Optional[Any] = None):
        self.cookies = cookies
        self.browser = browser
        self.rclone = rclone
        self.torrents = torrents
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg") or "ffmpeg"
        self.max_streams = max(1, max_streams)
        self.allow_private = allow_private
        self.tasks: "collections.OrderedDict[str, Task]" = collections.OrderedDict()

    @property
    def available(self) -> bool:
        return bool(shutil.which(self.ffmpeg) or os.path.exists(self.ffmpeg))

    def active(self) -> List[Task]:
        return [t for t in self.tasks.values() if t.status in ("starting", "live", "retrying")]

    def listing(self) -> Dict[str, Any]:
        return {"available": self.available, "max": self.max_streams,
                "cookies": self.cookies.summary() if self.cookies else [],
                "browser": self.browser.status() if self.browser else {"available": False, "open": False},
                "torrent_available": bool(self.torrents and self.torrents.available),
                "tasks": [t.public() for t in reversed(list(self.tasks.values()))]}

    # ------------------------------------------------------------- start ---

    def _torrent_headers(self, body: Dict[str, Any]):
        """What to send when downloading a .torrent: saved cookies for that site, plus typed headers
        (only to the site of the original link, never to wherever it redirects)."""
        typed = parse_headers(body.get("headers"))
        host = urlsplit(str(body.get("source") or "").strip()).hostname

        def headers_for(url: str) -> Dict[str, str]:
            out: Dict[str, str] = {}
            matched = self.cookies.for_url(url) if self.cookies else []
            if matched:
                out["Cookie"] = "; ".join(f"{c.name}={c.value}" for c in matched)
            if urlsplit(url).hostname == host:
                out.update(typed)
            return out

        return headers_for

    async def start(self, body: Dict[str, Any]) -> Task:
        if not self.available:
            raise RestreamError("ffmpeg is not installed on the server. Use the provided Dockerfile.", 500)
        if len(self.active()) >= self.max_streams:
            raise RestreamError(f"{self.max_streams} streams are already running. Stop one first.", 409)

        target = build_target(body.get("rtmp"), body.get("key"))
        await _check_host(urlsplit(target).hostname or "", self.allow_private)

        kind = body.get("kind", "url")
        headers: Dict[str, str] = {}
        cookie_arg, proxy, matched, from_browser = "", "", [], False
        torrent_req: Optional[tuple] = None
        source = str(body.get("source") or "").strip()
        fetched: Optional[tuple] = None  # a .torrent already downloaded while recognising the link
        not_torrent = ""
        if kind == "url" and self.torrents is not None and self.torrents.available:
            if source.lower().startswith("magnet:"):
                kind = "torrent"
            elif may_be_torrent_link(source):
                try:
                    fetched = await fetch_torrent(source, self.allow_private, self._torrent_headers(body))
                    kind = "torrent"
                except TorrentError as e:
                    not_torrent = e.message  # carry on as an ordinary stream link, but say why

        if kind == "torrent":
            if self.torrents is None or not self.torrents.available:
                raise RestreamError("Torrent support isn't installed on the server (pip install libtorrent).", 500)
            full = bool(body.get("download_first"))
            if body.get("loop") and not full:
                raise RestreamError("Repeat isn't available for streaming torrents: the parts already streamed are deleted. "
                                    "Turn on \"download first\" to repeat.")
            tkind, tsrc = check_source(body.get("source"))
            flt = str(body.get("file_filter") or "").strip()[:200]
            src = ""  # the loopback URL is created in _run once the torrent's file list is known
            label = magnet_label(tsrc) if tkind == "magnet" else mask_url(tsrc)
            secrets_list = [(tsrc, label)]
            torrent_req = (tsrc, flt, full, self._torrent_headers(body), fetched)
        elif kind == "rclone":
            if self.rclone is None:
                raise RestreamError("Rclone isn't available.")
            path = str(body.get("source") or "").strip()
            name, sep, rest = path.partition(":")
            if not sep:
                raise RestreamError("Write the cloud file as remote:folder/video.mp4")
            fs = self.rclone.check_fs(name + ":")
            remote = self.rclone.check_path(rest, allow_empty=False)
            await self.rclone.ensure_running()
            src = self.rclone.object_url(fs, remote)
            headers = {"Authorization": self.rclone.auth_header}
            label = f"{fs}{remote}"
            secrets_list = [(src, label)]
        else:
            src = clean_url(body.get("source"), SOURCE_SCHEMES, "stream link")
            await _check_host(urlsplit(src).hostname or "", self.allow_private)
            headers = parse_headers(body.get("headers"))
            label = mask_url(src)
            secrets_list = [(src, label)]
            from_browser = False
            capture = str(body.get("capture") or "")
            if capture and self.browser is not None:
                info = await self.browser.stream_info(capture)
                if info["url"] == src:  # the form still shows the link the browser found
                    headers = {**info["headers"], **headers}  # what the person typed wins
                    secrets_list += [(v, "••••") for v in info["cookie_values"] if len(v) >= 6]
                    from_browser = True
            matched = [] if from_browser or not self.cookies else self.cookies.for_url(src)
            cookie_arg = ffmpeg_cookie_arg(matched)
            secrets_list += [(c.value, "••••") for c in matched if len(c.value) >= 6]
            proxy = clean_proxy(body.get("proxy"))
            if proxy:
                await _check_host(urlsplit(proxy).hostname or "", self.allow_private)
                secrets_list.append((proxy, mask_url(proxy)))

        options = {
            "realtime": bool(body.get("realtime", True)),
            "loop": bool(body.get("loop", False)),
            "reconnect": bool(body.get("reconnect", True)),
            "aac": bool(body.get("aac", False)),
            "retry": bool(body.get("retry", True)),
        }
        task = Task(label, mask_target(target), options)
        key = (body.get("key") or "").strip().strip("/")
        task.secrets = secrets_list + [(target, task.target_label)] + ([(key, "••••")] if len(key) >= 4 else [])
        if headers:
            task.secrets += [(v, "••••") for v in headers.values() if len(v) >= 6]
        task.cookie_arg, task.proxy = cookie_arg, proxy
        if from_browser:
            task.log.append("Fetching with the browser's cookies, User-Agent and Referer.")
            task.log.append("The browser was closed to free memory (logins are kept).")
            asyncio.ensure_future(self.browser.close())  # the task already holds everything it needs
        elif kind == "url" and self.cookies and self.cookies.cookies:
            task.log.append(f"Sending {len(matched)} saved cookie(s) for this site." if matched else
                            "No saved cookie matches this site's address, so none are sent.")
        if proxy:
            task.log.append(f"Fetching the source through the proxy {mask_url(proxy)}.")
        if not_torrent:
            task.log.append(f"Not opened as a torrent: {not_torrent}")
        self.tasks[task.id] = task
        while len(self.tasks) > KEEP_FINISHED + len(self.active()):
            oldest = next((i for i, t in self.tasks.items() if t.status not in ("starting", "live", "retrying")), None)
            if oldest is None:
                break
            self.tasks.pop(oldest)
        task.runner = asyncio.ensure_future(self._run(task, src, target, headers, torrent_req))
        return task

    async def stop(self, task_id: str) -> None:
        t = self.tasks.get(task_id)
        if not t:
            raise RestreamError("Unknown stream.", 404)
        await self._stop(t)

    async def _stop(self, t: Task) -> None:
        t.stop_requested = True
        if t.proc and t.proc.returncode is None:
            try:
                t.proc.terminate()
                await asyncio.wait_for(t.proc.wait(), 5)
            except (asyncio.TimeoutError, ProcessLookupError):
                try:
                    t.proc.kill()
                except ProcessLookupError:
                    pass
        if t.runner:
            try:
                await asyncio.wait_for(asyncio.shield(t.runner), 8)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

    async def stop_all(self) -> None:
        for t in list(self.active()):
            await self._stop(t)

    def clear_finished(self) -> None:
        for i in [i for i, t in self.tasks.items() if t.status not in ("starting", "live", "retrying")]:
            self.tasks.pop(i)

    # --------------------------------------------------------------- run ---

    async def _run(self, t: Task, src: str, target: str, headers: Dict[str, str],
                   torrent_req: Optional[tuple] = None) -> None:
        o = t.options
        try:
            if torrent_req:
                t.stage = "Fetching torrent metadata…"
                try:
                    assert self.torrents is not None
                    t.torrent = await self.torrents.open(
                        torrent_req[0], torrent_req[1], should_stop=lambda: t.stop_requested,
                        progress=lambda s: setattr(t, "stage", s), allow_private=self.allow_private,
                        full=torrent_req[2], headers_for=torrent_req[3], fetched=torrent_req[4])
                except TorrentError as e:
                    if t.stop_requested:
                        t.status, t.stage = "stopped", "Stopped."
                    else:
                        t.status, t.stage, t.error = "failed", "Failed.", t.mask(e.message)
                    return
                t.label = t.torrent.title
                t.secrets.append((t.torrent.url, t.torrent.title))
                src = t.torrent.url
                t.stage = "Buffering…"
            while True:
                code = await self._once(t, src, target, headers)
                if t.stop_requested:
                    t.status, t.stage = "stopped", "Stopped."
                    break
                if code == 0:
                    t.status, t.stage = "ended", "Finished: the source ended."
                    break
                err = t.mask(" | ".join(list(t.log)[-3:]))[:300] or f"ffmpeg exited with code {code}"
                if o["retry"] and t.ever_live and t.attempts < MAX_RETRIES:
                    t.attempts += 1
                    if t.torrent:
                        t.base_pos = t.pos  # ffmpeg restarts at the same place in the video
                    t.status, t.stage = "retrying", f"Lost the stream ({err[:120]}). Reconnecting in {RETRY_DELAY} s…"
                    for _ in range(RETRY_DELAY * 2):
                        if t.stop_requested:
                            break
                        await asyncio.sleep(0.5)
                    if t.stop_requested:
                        t.status, t.stage = "stopped", "Stopped."
                        break
                    continue
                t.status, t.stage, t.error = "failed", "Failed.", err
                break
        except Exception as e:  # never leave a task "live" because of a bug
            log.exception("restream task crashed")
            t.status, t.stage, t.error = "failed", "Failed.", f"Internal error ({type(e).__name__}): {t.mask(str(e))[:300]}"
        finally:
            if t.torrent and self.torrents:
                await self.torrents.release(t.torrent)  # deletes everything it downloaded
            t.ended = time.time()
            t.kbps, t.speed = 0.0, ""

    async def _once(self, t: Task, src: str, target: str, headers: Dict[str, str]) -> int:
        o = t.options
        args = build_args(self.ffmpeg, src, target, headers=headers, realtime=o["realtime"],
                          loop=o["loop"], reconnect=o["reconnect"], aac=o["aac"], start_at=t.base_pos, cookies=t.cookie_arg, proxy=t.proxy)
        t.status = "starting" if not t.ever_live else "retrying"
        t.stage = "Connecting…"
        t.pos, t.speed, t.kbps = t.base_pos, "", 0.0
        state_start = t.base_pos
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=_child_env({}),
            )
        except FileNotFoundError:
            t.log.append("ffmpeg not found")
            return 127
        t.proc = proc
        state = {"last_change": time.time(), "last_pos": -1.0}
        start_to = TORRENT_START_TIMEOUT if t.torrent else START_TIMEOUT
        stall_to = TORRENT_STALL_TIMEOUT if t.torrent else STALL_TIMEOUT

        async def read_progress() -> None:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                k, _, v = raw.decode("utf-8", "replace").strip().partition("=")
                if k in ("out_time_us", "out_time_ms") and v.lstrip("-").isdigit():
                    rel = max(0.0, int(v) / 1e6)  # seconds sent by this ffmpeg run
                    t.pos = state_start + rel
                    if t.pos != state["last_pos"]:
                        state["last_pos"], state["last_change"] = t.pos, time.time()
                    if rel > 0 and not t.ever_live or (rel > 0 and t.status != "live"):
                        t.ever_live = True
                        t.status = "live"
                elif k == "bitrate":
                    m = re.match(r"([\d.]+)kbits/s", v)
                    t.kbps = float(m.group(1)) if m else 0.0
                elif k == "speed":
                    t.speed = v.strip()
                if t.status == "live":
                    t.stage = f"Live · {_fmt(t.pos)}" + (f" · {t.speed}" if t.speed else "")

        async def read_log() -> None:
            assert proc.stderr is not None
            async for raw in proc.stderr:
                line = t.mask(raw.decode("utf-8", "replace").strip())
                if line:
                    t.log.append(line[:300])

        readers = [asyncio.ensure_future(read_progress()), asyncio.ensure_future(read_log())]
        started = time.time()
        try:
            while proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), 1)
                except asyncio.TimeoutError:
                    pass
                if t.stop_requested:
                    break
                now = time.time()
                if t.status != "live" and now - started > start_to:
                    t.log.append(f"No data reached the stream server in {start_to} s. Check the link, address and key.")
                    proc.kill()
                elif t.status == "live" and now - state["last_change"] > stall_to:
                    t.log.append(f"The stream stalled for {stall_to} s.")
                    proc.kill()
            if proc.returncode is None:
                await self._terminate(proc)
            await proc.wait()
        finally:
            if proc.returncode is None:
                proc.kill()
            await asyncio.gather(*readers, return_exceptions=True)
        return proc.returncode if proc.returncode is not None else 1

    @staticmethod
    async def _terminate(proc: asyncio.subprocess.Process) -> None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 5)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass


def _fmt(sec: float) -> str:
    s = int(max(0, sec))
    return "%d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60)
