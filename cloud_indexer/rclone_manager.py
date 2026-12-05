"""rclone for the index: config handling, a private `rclone rcd`, and safe helpers.

How it fits together
--------------------
* The rclone.conf comes from a GitHub gist or an upload on the /rclone page and is
  saved to ``RCLONE_CONFIG_FILE`` (0600). An encrypted config is supported: the
  password is only kept in memory (or taken from ``RCLONE_CONFIG_PASS``).
* ``rclone rcd`` is started on 127.0.0.1 with a random port and random credentials.
  The browser never talks to it: every call goes through the views, which only
  forward a fixed list of operations and build the ``fs`` strings themselves from
  remotes that exist in the config.
* Remotes that would expose the server's own disk (``local``, or an alias/crypt/union
  pointing at it) or that run an external command are hidden unless
  ``RCLONE_ALLOW_LOCAL`` is set, because the same disk holds your Telegram login.
"""
import asyncio
import base64
import collections
import configparser
import logging
import os
import re
import secrets
import shutil
import socket
import tempfile
import time
import json
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import aiohttp

from .user_config import GistError, MAX_FETCH_BYTES, default_http_get, parse_gist_id

log = logging.getLogger(__name__)

MAX_CONF_BYTES = 1024 * 1024
ENC_MARK = "RCLONE_ENCRYPT_V0:"
CONF_NAMES = ("rclone.conf", "rclone.config", ".rclone.conf", "rclone")
RAW_HOST = "gist.githubusercontent.com"

# Only these environment variables reach rclone (never API_HASH, SECRET_KEY, ...).
_KEEP_ENV = {
    "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ", "USER",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
}

# Remote names are put inside "[...]" in URLs and "name:" strings, so keep them plain.
_NAME_OK = re.compile(r"^[^\[\]:/\\\x00-\x1f]+$")
NEW_NAME_OK = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+@ -]{0,62}$")

# Backends that point at another remote (and the option holding the target).
_WRAPPERS_SINGLE = {"alias": "remote", "crypt": "remote", "chunker": "remote",
                    "compress": "remote", "hasher": "remote", "cache": "remote"}
_WRAPPERS_MULTI = {"union": "upstreams", "combine": "upstreams"}


class RcloneError(Exception):
    """Something the user can act on. The message is safe to show."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def is_encrypted(text: str) -> bool:
    return ENC_MARK in text[:400]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _child_env(extra: Dict[str, str]) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _KEEP_ENV or k.startswith("RCLONE_")}
    env.update(extra)
    return env


# --------------------------------------------------------------------------- #
# Which remotes may be shown
# --------------------------------------------------------------------------- #


def _targets(cfg: Dict[str, Any]) -> List[str]:
    """The ``name:path`` strings a wrapper remote points at (fail closed: anything
    odd is returned as-is and then rejected by the caller)."""
    t = cfg.get("type", "")
    if t in _WRAPPERS_SINGLE:
        return [str(cfg.get(_WRAPPERS_SINGLE[t], ""))]
    if t in _WRAPPERS_MULTI:
        out = []
        for tok in str(cfg.get(_WRAPPERS_MULTI[t], "")).split():
            if t == "combine" and "=" in tok:
                tok = tok.split("=", 1)[1]
            out.append(tok)
        return out
    return []


def classify(
    dump: Dict[str, Dict[str, Any]], allow_local: bool
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Split a ``config/dump`` into (visible remotes, {hidden name: reason})."""
    verdict: Dict[str, Optional[str]] = {}

    def check(name: str, trail: Tuple[str, ...] = ()) -> Optional[str]:
        """None if the remote is fine, else the reason it is hidden."""
        if name in verdict:
            return verdict[name]
        cfg = dump.get(name)
        if not isinstance(cfg, dict):
            return "unknown remote"
        if name in trail:
            return "refers to itself"
        reason: Optional[str] = None
        t = str(cfg.get("type", ""))
        if not _NAME_OK.match(name):
            reason = "unsupported characters in the name"
        elif not t:
            reason = "no type"
        elif t == "local" and not allow_local:
            reason = "local disk of the server"
        elif str(cfg.get("ssh", "")).strip():
            reason = "runs an external command"
        else:
            for target in _targets(cfg):
                m = re.match(r"^([^:/\\]+):", target)
                if not m or m.group(1) not in dump:
                    if not allow_local:
                        reason = "points at the server's disk or an inline backend"
                        break
                    continue
                sub = check(m.group(1), trail + (name,))
                if sub:
                    reason = f"points at a hidden remote ({m.group(1)})"
                    break
        verdict[name] = reason
        return reason

    visible: Dict[str, Dict[str, Any]] = {}
    hidden: Dict[str, str] = {}
    for name in dump:
        reason = check(name)
        if reason:
            hidden[name] = reason
        else:
            cfg = dump[name]
            visible[name] = {
                "type": str(cfg.get("type", "")),
                "provider": str(cfg.get("provider", "")) or None,
            }
    return visible, hidden


# --------------------------------------------------------------------------- #
# Manager
# --------------------------------------------------------------------------- #


class JobInfo:
    def __init__(self, jobid: int, kind: str, src: Dict[str, str], dst: Dict[str, str],
                 purge_src: bool = False):
        self.id = jobid
        self.kind = kind  # copy | move | sync
        self.src = src
        self.dst = dst
        self.purge_src = purge_src
        self.purged = False
        self.stopped = False
        self.final: Optional[Dict[str, Any]] = None  # cached once finished


class RcloneManager:
    def __init__(
        self,
        config_path: str,
        github_token: Optional[str] = None,
        initial_gist: Optional[str] = None,
        rclone_bin: Optional[str] = None,
        allow_local: bool = False,
    ):
        self.config_path = Path(config_path)
        self.meta_path = Path(str(config_path) + ".meta.json")
        self.github_token = github_token
        self.initial_gist = initial_gist
        self.rclone_bin = rclone_bin or shutil.which("rclone") or "rclone"
        self.allow_local = allow_local

        self.meta: Dict[str, Any] = {}
        self.persist_error: Optional[str] = None
        self.last_error: Optional[str] = None
        self.remotes: Dict[str, Dict[str, Any]] = {}
        self.hidden: Dict[str, str] = {}
        self.dump: Dict[str, Dict[str, Any]] = {}
        self.jobs: "collections.OrderedDict[int, JobInfo]" = collections.OrderedDict()
        self._password: Optional[str] = os.environ.get("RCLONE_CONFIG_PASS") or None
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader: Optional[asyncio.Task] = None
        self._tail: Deque[str] = collections.deque(maxlen=60)
        self._port = 0
        self._auth = ""
        self._session: Optional[aiohttp.ClientSession] = None
        self._lock = asyncio.Lock()
        self._last_start = 0.0
        self._providers: Optional[List[Dict[str, Any]]] = None
        self.thumbs: Any = None  # set by main.py (ThumbnailService)

    # ------------------------------------------------------------ state ---- #

    @property
    def configured(self) -> bool:
        return self.config_path.exists()

    @property
    def encrypted(self) -> bool:
        try:
            with open(self.config_path, "r", encoding="utf-8", errors="replace") as f:
                return is_encrypted(f.read(400))
        except OSError:
            return False

    @property
    def locked(self) -> bool:
        return self.configured and self.encrypted and not self._password

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and bool(self._port)

    def state(self) -> Dict[str, Any]:
        return {
            "configured": self.configured,
            "locked": self.locked,
            "running": self.running,
            "error": self.last_error,
            "remotes": [{"name": n, **v} for n, v in self.remotes.items()],
            "hidden": [{"name": n, "reason": r} for n, r in self.hidden.items()],
            "origin": self.meta.get("origin"),
            "gist_url": self.meta.get("gist_url", ""),
            "gist_file": self.meta.get("gist_file", ""),
            "persist_error": self.persist_error,
            "thumbnails": bool(getattr(self.thumbs, "enabled", True)),
            "rclone_found": bool(shutil.which(self.rclone_bin) or os.path.exists(self.rclone_bin)),
        }

    # ------------------------------------------------------- lifecycle ---- #

    async def startup(self) -> None:
        self._session = aiohttp.ClientSession()
        try:
            self.meta = json.loads(self.meta_path.read_text("utf-8"))
        except (OSError, ValueError):
            self.meta = {}
        if not self.configured and self.initial_gist:
            try:
                await self.load_from_gist(self.initial_gist, start=False)
            except (GistError, RcloneError) as e:
                self.last_error = f"RCLONE_GIST_URL: {getattr(e, 'message', str(e))}"
                log.warning("Could not load RCLONE_GIST_URL: %s", e)
        if self.configured and not self.locked:
            try:
                await self._start()
            except RcloneError as e:
                self.last_error = e.message
                log.warning("rclone did not start: %s", e.message)

    async def shutdown(self) -> None:
        await self._kill()
        if self._session:
            await self._session.close()
            self._session = None

    async def ensure_running(self) -> None:
        """Called before every API use: start (or restart after a crash) if needed."""
        if self.running:
            return
        if not self.configured:
            raise RcloneError("No rclone.conf yet. Load one first.", 409)
        if self.locked:
            raise RcloneError("The rclone.conf is encrypted. Enter its password first.", 409)
        async with self._lock:
            if self.running:
                return
            if time.time() - self._last_start < 3:
                raise RcloneError(self.last_error or "rclone is not running.", 503)
            await self._start()

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        self._port = 0
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if proc and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 5)
            except (asyncio.TimeoutError, ProcessLookupError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    async def _start(self) -> None:
        await self._kill()
        self._last_start = time.time()
        self._tail.clear()
        self.jobs.clear()
        self._providers = None
        port = _free_port()
        user, pw = "tgindex", secrets.token_urlsafe(24)
        extra = {"RCLONE_RC_USER": user, "RCLONE_RC_PASS": pw}
        if self._password:
            extra["RCLONE_CONFIG_PASS"] = self._password
        args = [
            self.rclone_bin, "rcd", "--rc-serve", "--rc-addr", f"127.0.0.1:{port}",
            "--rc-job-expire-duration", "24h", "--copy-links",
            "--config", str(self.config_path), "--ask-password=false",
        ]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=_child_env(extra),
            )
        except FileNotFoundError:
            raise RcloneError(
                "rclone is not installed on the server. Use the provided Dockerfile "
                "(it installs rclone) or set RCLONE_BIN.", 500)
        self._reader = asyncio.ensure_future(self._drain(self._proc))
        self._port = port
        self._auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()

        deadline = time.time() + 25
        while time.time() < deadline:
            if self._proc.returncode is not None:
                break
            try:
                await self._post("core/version", {}, timeout=3)
                self.last_error = None
                await self.refresh_remotes()
                return
            except RcloneError:
                await asyncio.sleep(0.3)
        tail = "\n".join(list(self._tail)[-8:])
        await self._kill()
        low = tail.lower()
        if "password" in low or "decrypt" in low or "encrypted" in low:
            self._password = None if not os.environ.get("RCLONE_CONFIG_PASS") else self._password
            raise RcloneError("Wrong rclone.conf password (or the file can't be decrypted).")
        raise RcloneError("rclone did not start. " + (tail[-400:] if tail else ""), 500)

    async def _drain(self, proc: asyncio.subprocess.Process) -> None:
        try:
            assert proc.stdout is not None
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                self._tail.append(text)
                log.debug("rclone: %s", text)
        except asyncio.CancelledError:
            pass
        finally:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), 1)
                except asyncio.TimeoutError:
                    pass
            if self._proc is proc and proc.returncode is not None:
                self.last_error = "rclone stopped unexpectedly: " + " | ".join(list(self._tail)[-3:])

    # ------------------------------------------------------------ RC ------- #

    async def _post(self, op: str, payload: Dict[str, Any], timeout: Optional[float] = 120) -> Any:
        if not self._port or not self._session:
            raise RcloneError("rclone is not running.", 503)
        try:
            async with self._session.post(
                f"http://127.0.0.1:{self._port}/{op}",
                json=payload,
                headers={"Authorization": self._auth},
                timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=5),
            ) as resp:
                body = await resp.read()
                try:
                    data = json.loads(body.decode("utf-8") or "{}")
                except ValueError:
                    data = {"error": body.decode("utf-8", "replace")[:300]}
                if resp.status >= 400:
                    msg = data.get("error") if isinstance(data, dict) else None
                    raise RcloneError(str(msg or f"rclone returned HTTP {resp.status}"),
                                      502 if resp.status >= 500 else resp.status)
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise RcloneError(f"Could not reach rclone ({type(e).__name__}).", 503)

    async def rc(self, op: str, payload: Optional[Dict[str, Any]] = None,
                 timeout: Optional[float] = 120) -> Any:
        await self.ensure_running()
        return await self._post(op, payload or {}, timeout)

    async def refresh_remotes(self) -> None:
        dump = await self._post("config/dump", {})
        if not isinstance(dump, dict):
            dump = {}
        self.dump = dump
        self.remotes, self.hidden = classify(dump, self.allow_local)

    async def providers(self) -> List[Dict[str, Any]]:
        if self._providers is None:
            data = await self.rc("config/providers")
            out = []
            for p in data.get("providers", []):
                if p.get("Name") == "local" and not self.allow_local:
                    continue
                opts = []
                for o in p.get("Options", []):
                    if o.get("Advanced") and not o.get("Provider"):
                        continue
                    opts.append({
                        "Name": o.get("Name"),
                        "Help": str(o.get("Help", "")).split("\n")[0],
                        "Default": o.get("Default"),
                        "DefaultStr": o.get("DefaultStr", ""),
                        "Type": o.get("Type"),
                        "Required": bool(o.get("Required")),
                        "IsPassword": bool(o.get("IsPassword")),
                        "Provider": o.get("Provider"),
                        "Advanced": bool(o.get("Advanced")),
                        "Examples": [{"Value": e.get("Value"), "Help": e.get("Help")}
                                     for e in (o.get("Examples") or [])][:60],
                    })
                out.append({"Name": p.get("Name"), "Description": p.get("Description"),
                            "Options": opts})
            out.sort(key=lambda p: str(p["Description"]).lower())
            self._providers = out
        return self._providers

    # -------------------------------------------------- input checking ---- #

    def check_fs(self, fs: Any) -> str:
        """``fs`` must be exactly ``name:`` for a visible remote."""
        if not isinstance(fs, str) or not fs.endswith(":") or fs[:-1] not in self.remotes:
            raise RcloneError("Unknown remote.", 404)
        return fs

    @staticmethod
    def check_path(path: Any, allow_empty: bool = True) -> str:
        if path is None:
            path = ""
        if not isinstance(path, str) or "\x00" in path or len(path) > 4096:
            raise RcloneError("Invalid path.")
        path = path.strip("/")
        if any(seg == ".." for seg in path.split("/")):
            raise RcloneError("Invalid path.")
        if not path and not allow_empty:
            raise RcloneError("A path is required.")
        return path

    def check_target(self, t: Any, allow_empty: bool = True) -> Dict[str, str]:
        if not isinstance(t, dict):
            raise RcloneError("Invalid target.")
        return {"fs": self.check_fs(t.get("fs")),
                "remote": self.check_path(t.get("remote"), allow_empty)}

    def object_url(self, fs: str, remote: str) -> str:
        """URL of an object on the private rcd (``/[remote:]/path``)."""
        return (f"http://127.0.0.1:{self._port}/" + quote(f"[{fs}]", safe="")
                + "/" + quote(remote, safe="/"))

    @property
    def auth_header(self) -> str:
        return self._auth

    async def open_object(self, fs: str, remote: str,
                          range_header: Optional[str] = None) -> aiohttp.ClientResponse:
        """GET an object from rcd; the caller must ``release()`` the response."""
        await self.ensure_running()
        headers = {"Authorization": self._auth}
        if range_header:
            headers["Range"] = range_header
        assert self._session is not None
        try:
            resp = await self._session.get(
                self.object_url(fs, remote), headers=headers,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=120),
            )
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise RcloneError("Could not reach rclone.", 503)
        if resp.status >= 400 and resp.status != 416:
            resp.release()
            raise RcloneError("File not found." if resp.status == 404 else
                              f"rclone returned HTTP {resp.status}.", resp.status)
        return resp

    async def upload(self, fs: str, directory: str, request: Any) -> Any:
        """Forward a browser multipart upload straight to rcd's uploadfile."""
        await self.ensure_running()
        assert self._session is not None
        headers = {"Authorization": self._auth,
                   "Content-Type": request.headers.get("Content-Type", "")}
        if request.headers.get("Content-Length"):
            headers["Content-Length"] = request.headers["Content-Length"]
        url = (f"http://127.0.0.1:{self._port}/operations/uploadfile?fs=" + quote(fs, safe="")
               + "&remote=" + quote(directory, safe=""))
        try:
            async with self._session.post(
                url, data=request.content, headers=headers,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),
            ) as resp:
                body = await resp.read()
                if resp.status >= 400:
                    try:
                        msg = json.loads(body).get("error")
                    except ValueError:
                        msg = None
                    raise RcloneError(str(msg or f"Upload failed (HTTP {resp.status})."),
                                      502 if resp.status >= 500 else resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise RcloneError(f"Upload failed ({type(e).__name__}).", 502)

    # ------------------------------------------------------------ jobs ---- #

    def track_job(self, info: JobInfo) -> None:
        self.jobs[info.id] = info
        while len(self.jobs) > 100:
            self.jobs.popitem(last=False)

    async def job_list(self) -> List[Dict[str, Any]]:
        out = []
        for info in reversed(list(self.jobs.values())):
            if info.final is not None:
                out.append(info.final)
                continue
            try:
                st = await self._post("job/status", {"jobid": info.id}, timeout=10)
                stats = await self._post("core/stats", {"group": f"job/{info.id}"}, timeout=10)
            except RcloneError:
                continue
            finished = bool(st.get("finished"))
            ok = bool(st.get("success"))
            if finished and ok and info.purge_src and not info.purged:
                info.purged = True
                try:
                    await self._post("operations/purge",
                                     {"fs": info.src["fs"], "remote": info.src["remote"]})
                except RcloneError:
                    pass
            state = "running"
            if finished:
                state = "stopped" if info.stopped else ("done" if ok else "failed")
            item = {
                "id": info.id, "kind": info.kind, "state": state,
                "error": st.get("error") or "",
                "duration": st.get("duration") or 0,
                "bytes": stats.get("bytes", 0), "totalBytes": stats.get("totalBytes", 0),
                "transfers": stats.get("transfers", 0),
                "totalTransfers": stats.get("totalTransfers", 0),
                "speed": stats.get("speed", 0),
                "src": info.src, "dst": info.dst,
            }
            if finished:
                info.final = item
            out.append(item)
        return out

    # ----------------------------------------------------- config input ---- #

    @staticmethod
    def validate_conf(text: str, require_section: bool = True) -> None:
        if len(text.encode("utf-8")) > MAX_CONF_BYTES:
            raise RcloneError("That file is larger than 1 MB, so it is probably not an rclone.conf.")
        if "\x00" in text:
            raise RcloneError("That doesn't look like a text file.")
        if is_encrypted(text):
            return
        parser = configparser.RawConfigParser(strict=False, interpolation=None,
                                              delimiters=("=",), allow_no_value=True)
        parser.optionxform = str  # type: ignore[assignment]
        try:
            parser.read_string(text)
        except configparser.Error:
            raise RcloneError("That doesn't look like an rclone.conf (expected [remote] sections).")
        if require_section and not parser.sections():
            raise RcloneError("That rclone.conf has no [remote] sections.")

    def _write_conf(self, text: str) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.config_path.parent), prefix=".rclone-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text if text.endswith("\n") else text + "\n")
            os.replace(tmp, self.config_path)
            os.chmod(self.config_path, 0o600)
            self.persist_error = None
        except OSError as e:
            self.persist_error = type(e).__name__
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise RcloneError("Could not save the rclone.conf on the server "
                              f"({type(e).__name__}). Check the folder is writable.", 500)

    def _write_meta(self) -> None:
        try:
            fd, tmp = tempfile.mkstemp(dir=str(self.config_path.parent), prefix=".rclone-meta-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.meta, f)
            os.replace(tmp, self.meta_path)
            os.chmod(self.meta_path, 0o600)  # the gist link is a bearer secret
        except OSError:
            pass

    async def load_text(self, text: str, origin: str, password: Optional[str] = None,
                        start: bool = True, **meta: Any) -> None:
        """Validate, save and (re)start rclone with a new rclone.conf."""
        text = text.lstrip("\ufeff")
        self.validate_conf(text)
        old_text = None
        try:
            old_text = self.config_path.read_text("utf-8")
        except OSError:
            pass
        old_pw = self._password
        self._write_conf(text)
        if password:
            self._password = password
        elif not os.environ.get("RCLONE_CONFIG_PASS"):
            self._password = None
        self.meta = {"origin": origin, "updated": int(time.time()), **meta}
        self._write_meta()
        self.remotes, self.hidden = {}, {}
        self.last_error = None
        if not start:
            return
        if self.locked:
            await self._kill()
            return
        try:
            async with self._lock:
                await self._start()
        except RcloneError:
            # keep the previous working config instead of leaving a broken one
            if old_text is not None:
                self._write_conf(old_text)
            self._password = old_pw
            raise

    async def load_from_gist(self, text: str, password: Optional[str] = None,
                             start: bool = True) -> None:
        conf, gist_id, filename = await self._fetch_gist(text)
        await self.load_text(conf, "gist", password, start=start,
                             gist_url=f"https://gist.github.com/{gist_id}", gist_file=filename)

    async def refetch_gist(self) -> None:
        url = self.meta.get("gist_url")
        if not url:
            raise RcloneError("No gist was loaded yet.")
        await self.load_from_gist(url, None)

    async def unlock(self, password: str) -> None:
        if not password:
            raise RcloneError("Enter the password.")
        if not self.configured or not self.encrypted:
            raise RcloneError("The rclone.conf is not encrypted.")
        self._password = password
        try:
            async with self._lock:
                await self._start()
        except RcloneError:
            self._password = None
            raise

    async def new_empty(self) -> None:
        await self.load_text("# rclone.conf\n", "empty")

    async def clear(self) -> None:
        await self._kill()
        for p in (self.config_path, self.meta_path):
            try:
                p.unlink()
            except OSError:
                pass
        self.meta, self.remotes, self.hidden, self.jobs = {}, {}, {}, collections.OrderedDict()
        if not os.environ.get("RCLONE_CONFIG_PASS"):
            self._password = None
        self.last_error = None

    async def _fetch_gist(self, text: str) -> Tuple[str, str, str]:
        gist_id = parse_gist_id(text)
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "tg-index",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        status, body, rh = await default_http_get(f"https://api.github.com/gists/{gist_id}", headers)
        if status == 404:
            raise GistError("Gist not found. Check the link (it may have been deleted).")
        if status == 401:
            raise GistError("GitHub rejected the configured GITHUB_TOKEN.")
        if status in (403, 429):
            if rh.get("x-ratelimit-remaining") == "0":
                raise GistError("GitHub's rate limit was hit. Wait a bit, or set a GITHUB_TOKEN.")
            raise GistError(f"GitHub refused the request (HTTP {status}).")
        if status != 200:
            raise GistError(f"GitHub returned an unexpected response (HTTP {status}).")
        try:
            files = json.loads(body.decode("utf-8"))["files"]
            if not isinstance(files, dict) or not files:
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise GistError("GitHub returned something that doesn't look like a gist.")

        lowered = {n.lower(): n for n in files}
        name = next((lowered[c] for c in CONF_NAMES if c in lowered), None)
        if name is None:
            conf_names = [n for n in files if n.lower().endswith((".conf", ".config"))]
            if len(conf_names) == 1:
                name = conf_names[0]
            elif len(files) == 1:
                name = next(iter(files))
            else:
                raise GistError('Name the file in the gist "rclone.conf".')
        info = files[name]
        if not isinstance(info, dict):
            raise GistError("GitHub returned something that doesn't look like a gist.")
        content = info.get("content")
        if info.get("truncated") or content is None:
            raw = urlparse(info.get("raw_url") or "")
            if raw.scheme != "https" or (raw.hostname or "").lower() != RAW_HOST:
                raise GistError(f"Couldn't download {name} from the gist.")
            status, raw_body, _ = await default_http_get(raw.geturl(), {"User-Agent": "tg-index"})
            if status != 200:
                raise GistError(f"Couldn't download {name} (HTTP {status}).")
            try:
                content = raw_body.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise GistError(f"{name} is not valid UTF-8 text.")
        return content, gist_id, name


__all__ = ["RcloneManager", "RcloneError", "JobInfo", "classify", "is_encrypted", "MAX_FETCH_BYTES"]
