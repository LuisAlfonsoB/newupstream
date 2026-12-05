"""The Rclone tab: page, config loading, a whitelisted API, file streaming, thumbnails.

Nothing here lets the browser talk to rclone directly. Each operation below builds
the rclone call itself from validated pieces (a remote that exists in the config plus
a plain path), so the client can't ask for anything else (no ``core/command``, no
``options/set``, no inline ``:local:`` backends, ...).
"""
import asyncio
import datetime
import json
import logging
import mimetypes
import time
import zipfile
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import quote

import aiohttp_jinja2
from aiohttp import web

from ..config import block_downloads
from ..rclone_manager import (
    MAX_CONF_BYTES,
    NEW_NAME_OK,
    JobInfo,
    RcloneError,
    RcloneManager,
    classify,
)
from ..rclone_thumbs import kind_of
from ..user_config import GistError
from .base import BaseView
from .guards import reject_cross_site
from .zip_view import _Sink

log = logging.getLogger(__name__)

MAX_ZIP_FILES = 5000
MAX_DELETE_ITEMS = 500
INLINE_OK = ("image/", "video/", "audio/")


def _mgr(req: web.Request) -> RcloneManager:
    return req.app["rclone"]


def _guard(req: web.Request) -> RcloneManager:
    """The rclone tab can read, change and delete cloud files, so it only works
    when the site itself is password protected."""
    if not req.app["is_authenticated"]:
        raise web.HTTPForbidden(
            text="Set TGINDEX_USERNAME and PASSWORD to enable the rclone tab."
        )
    return _mgr(req)


def _json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _basename(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def _parent(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[0] if "/" in path.rstrip("/") else ""


def _clean_name(name: Any) -> str:
    if not isinstance(name, str):
        raise RcloneError("Invalid name.")
    name = name.strip()
    if not name or "/" in name or "\\" in name or name in (".", "..") or "\x00" in name:
        raise RcloneError("Invalid name.")
    return name


def _api(fn: Callable[..., Awaitable[web.StreamResponse]]):
    """Guard + CSRF + uniform error replies for the JSON endpoints."""

    async def wrapper(self, req: web.Request) -> web.StreamResponse:
        _guard(req)
        if req.method != "GET":
            reject_cross_site(req)
        try:
            return await fn(self, req)
        except RcloneError as e:
            return _json_error(e.message, e.status)
        except GistError as e:
            return _json_error(str(e), 400)
        except web.HTTPException:
            raise
        except Exception:
            log.exception("rclone endpoint failed")
            return _json_error("Something went wrong on the server.", 500)

    wrapper.__name__ = fn.__name__
    return wrapper


async def _body(req: web.Request) -> Dict[str, Any]:
    try:
        data = await req.json()
    except (ValueError, UnicodeDecodeError):
        raise RcloneError("Invalid request.")
    if not isinstance(data, dict):
        raise RcloneError("Invalid request.")
    return data


# --------------------------------------------------------------------------- #
# Operations (POST /rclone/api/op/{name}, JSON in, JSON out)
# --------------------------------------------------------------------------- #


async def op_list(m: RcloneManager, b: Dict[str, Any]) -> Dict[str, Any]:
    t = m.check_target(b)
    data = await m.rc("operations/list", {"fs": t["fs"], "remote": t["remote"], "opt": {}},
                      timeout=300)
    items = []
    for e in data.get("list") or []:
        name = str(e.get("Name", ""))
        if not name:
            continue
        is_dir = bool(e.get("IsDir"))
        items.append({
            "name": name,
            "path": f"{t['remote']}/{name}" if t["remote"] else name,
            "dir": is_dir,
            "size": -1 if is_dir else e.get("Size", -1),
            "mtime": e.get("ModTime", ""),
            "kind": None if is_dir else kind_of(name),
        })
    return {"items": items}


async def op_stat(m: RcloneManager, b: Dict[str, Any]) -> Dict[str, Any]:
    t = m.check_target(b, allow_empty=False)
    data = await m.rc("operations/stat", t)
    return {"item": data.get("item")}


async def op_mkdir(m: RcloneManager, b: Dict[str, Any]) -> Dict[str, Any]:
    t = m.check_target(b, allow_empty=False)
    await m.rc("operations/mkdir", t)
    return {"ok": True}


async def op_delete(m: RcloneManager, b: Dict[str, Any]) -> Dict[str, Any]:
    fs = m.check_fs(b.get("fs"))
    items = b.get("items")
    if not isinstance(items, list) or not items or len(items) > MAX_DELETE_ITEMS:
        raise RcloneError("Nothing to delete.")
    done = 0
    for it in items:
        if not isinstance(it, dict):
            raise RcloneError("Invalid request.")
        remote = m.check_path(it.get("remote"), allow_empty=False)
        await m.rc("operations/purge" if it.get("dir") else "operations/deletefile",
                   {"fs": fs, "remote": remote})
        done += 1
    return {"deleted": done}


async def _transfer(m: RcloneManager, src_in: Any, dst_in: Any, name_in: Any, kind: str) -> Dict[str, Any]:
    src = m.check_target(src_in, allow_empty=False)
    dst = m.check_target(dst_in)  # destination *folder*
    name = _clean_name(name_in) if name_in else _basename(src["remote"])
    dst_remote = f"{dst['remote']}/{name}" if dst["remote"] else name
    item = (await m.rc("operations/stat", src)).get("item")
    if not item:
        raise RcloneError("The source no longer exists.", 404)
    is_dir = bool(item.get("IsDir"))
    if src["fs"] == dst["fs"]:
        if dst_remote == src["remote"]:
            raise RcloneError("Source and destination are the same.")
        if is_dir and dst_remote.startswith(src["remote"] + "/"):
            raise RcloneError("A folder can't be copied or moved into itself.")
    if is_dir:
        payload: Dict[str, Any] = {
            "srcFs": src["fs"] + src["remote"], "dstFs": dst["fs"] + dst_remote,
            "_async": True, "createEmptySrcDirs": True,
        }
        if kind == "move":
            payload["deleteEmptySrcDirs"] = True
        op = "sync/move" if kind == "move" else "sync/copy"
    else:
        payload = {"srcFs": src["fs"], "srcRemote": src["remote"],
                   "dstFs": dst["fs"], "dstRemote": dst_remote, "_async": True}
        op = "operations/movefile" if kind == "move" else "operations/copyfile"
    res = await m.rc(op, payload)
    m.track_job(JobInfo(int(res["jobid"]), kind, src, {"fs": dst["fs"], "remote": dst_remote},
                        purge_src=(kind == "move" and is_dir)))
    return {"jobid": res["jobid"]}


async def op_copy(m, b):
    return await _transfer(m, b.get("src"), b.get("dst"), b.get("name"), "copy")


async def op_move(m, b):
    return await _transfer(m, b.get("src"), b.get("dst"), b.get("name"), "move")


async def op_rename(m, b):
    src = m.check_target(b, allow_empty=False)
    return await _transfer(m, src, {"fs": src["fs"], "remote": _parent(src["remote"])},
                           _clean_name(b.get("newName")), "move")


async def op_sync(m, b):
    src = m.check_target(b.get("src"))
    dst = m.check_target(b.get("dst"))
    if src["fs"] == dst["fs"]:
        s, d = src["remote"], dst["remote"]
        if s == d or (s and d.startswith(s + "/")) or (d and s.startswith(d + "/")) or not s or not d:
            raise RcloneError("Source and destination must be separate folders (and not the "
                              "top of a remote when both are on the same remote).")
    res = await m.rc("sync/sync", {"srcFs": src["fs"] + src["remote"],
                                   "dstFs": dst["fs"] + dst["remote"],
                                   "_async": True, "createEmptySrcDirs": True})
    m.track_job(JobInfo(int(res["jobid"]), "sync", src, dst))
    return {"jobid": res["jobid"]}


async def op_jobs(m, b):
    return {"jobs": await m.job_list()}


async def op_job_stop(m, b):
    try:
        jid = int(b.get("id"))
    except (TypeError, ValueError):
        raise RcloneError("Invalid job.")
    info = m.jobs.get(jid)
    if not info:
        raise RcloneError("Unknown job.", 404)
    await m.rc("job/stop", {"jobid": jid})
    info.stopped = True
    return {"ok": True}


async def op_job_clear(m, b):
    for jid in [j for j, i in m.jobs.items() if i.final is not None]:
        m.jobs.pop(jid, None)
    return {"ok": True}


async def op_publiclink(m, b):
    t = m.check_target(b, allow_empty=False)
    data = await m.rc("operations/publiclink", t)
    return {"url": data.get("url", "")}


async def op_size(m, b):
    t = m.check_target(b)
    data = await m.rc("operations/size", {"fs": t["fs"] + t["remote"]}, timeout=600)
    return {"count": data.get("count", 0), "bytes": data.get("bytes", 0)}


async def op_info(m, b):
    fs = m.check_fs(b.get("fs"))
    info = await m.rc("operations/fsinfo", {"fs": fs})
    feats = info.get("Features") or {}
    out: Dict[str, Any] = {"features": {
        "About": bool(feats.get("About")),
        "PublicLink": bool(feats.get("PublicLink")),
        "CanHaveEmptyDirectories": bool(feats.get("CanHaveEmptyDirectories", True)),
    }, "about": {}}
    if out["features"]["About"]:
        try:
            out["about"] = await m.rc("operations/about", {"fs": fs}, timeout=30)
        except RcloneError:
            pass
    return out


async def op_providers(m, b):
    return {"providers": await m.providers()}


def _stringify(params: Any) -> Dict[str, str]:
    if not isinstance(params, dict):
        raise RcloneError("Invalid parameters.")
    out: Dict[str, str] = {}
    for k, v in params.items():
        if not isinstance(k, str) or not k or not all(c.isalnum() or c == "_" for c in k):
            raise RcloneError("Invalid parameter name.")
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            out[k] = str(v)
        elif isinstance(v, str):
            if v != "":
                out[k] = v
        elif v is not None:
            raise RcloneError("Invalid parameter value.")
    return out


async def op_config_create(m, b):
    name = b.get("name")
    typ = b.get("type")
    if not isinstance(name, str) or not NEW_NAME_OK.match(name.strip()) or name.strip().endswith(" "):
        raise RcloneError("Use letters, numbers, _ . + @ - and spaces for the name.")
    name = name.strip()
    if name in m.dump:
        raise RcloneError(f"A remote called {name} already exists.", 409)
    if not isinstance(typ, str) or typ not in {p["Name"] for p in await m.providers()}:
        raise RcloneError("Choose a provider.")
    params = _stringify(b.get("parameters"))
    # Would the new remote be allowed? (e.g. an alias pointing at the server's disk is not.)
    test_dump = {**m.dump, name: {"type": typ, **params}}
    _, hidden = classify(test_dump, m.allow_local)
    if name in hidden:
        raise RcloneError(f"That remote isn't allowed here ({hidden[name]}).")
    res = await m.rc("config/create", {"name": name, "type": typ, "parameters": params,
                                       "opt": {"NonInteractive": True}})
    await m.refresh_remotes()
    needs_login = bool(isinstance(res, dict) and res.get("State")) and "token" not in m.dump.get(name, {})
    if needs_login and typ in {"drive", "dropbox", "onedrive", "box", "pcloud", "gphotos",
                               "googlecloudstorage", "hidrive", "yandex", "jottacloud",
                               "mailru", "sharefile", "premiumizeme", "putio", "zoho"}:
        try:
            await m.rc("config/delete", {"name": name})
        finally:
            await m.refresh_remotes()
        raise RcloneError(
            "This provider needs a browser login, which the server can't do. On your own "
            f"computer run: rclone authorize \"{typ}\" and paste the token it prints into "
            "the token field. (Or add the remote there and load your rclone.conf instead.)")
    return {"ok": True}


async def op_config_delete(m, b):
    name = b.get("name")
    if not isinstance(name, str) or name not in m.dump:
        raise RcloneError("Unknown remote.", 404)
    await m.rc("config/delete", {"name": name})
    await m.refresh_remotes()
    return {"ok": True}


OPS: Dict[str, Callable[[RcloneManager, Dict[str, Any]], Awaitable[Dict[str, Any]]]] = {
    "list": op_list, "stat": op_stat, "mkdir": op_mkdir, "delete": op_delete,
    "copy": op_copy, "move": op_move, "rename": op_rename, "sync": op_sync,
    "jobs": op_jobs, "job_stop": op_job_stop, "job_clear": op_job_clear,
    "publiclink": op_publiclink, "size": op_size, "info": op_info,
    "providers": op_providers, "config_create": op_config_create,
    "config_delete": op_config_delete,
}


# --------------------------------------------------------------------------- #
# View
# --------------------------------------------------------------------------- #


def _disposition(kind: str, name: str) -> str:
    ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name)
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"


class RcloneView(BaseView):
    @aiohttp_jinja2.template("rclone.html")
    async def rclone_get(self, req: web.Request) -> Dict[str, Any]:
        return {
            "title": "Rclone",
            "active_tab": "rclone",
            "authenticated": req.app["is_authenticated"],
            "enabled": req.app["is_authenticated"],
            "block_downloads": block_downloads,
        }

    @_api
    async def rclone_state(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        if m.running:
            try:
                await m.refresh_remotes()
            except RcloneError:
                pass
        return web.json_response(m.state())

    # ----------------------------------------------------------- config ---- #

    @_api
    async def rclone_config_gist(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        data = await req.post()
        await m.load_from_gist(str(data.get("gist", "")), str(data.get("password", "")) or None)
        return web.json_response(m.state())

    @_api
    async def rclone_config_refetch(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        await m.refetch_gist()
        return web.json_response(m.state())

    @_api
    async def rclone_config_upload(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        data = await req.post()
        text: Optional[str] = None
        field = data.get("file")
        if field is not None and hasattr(field, "file"):
            raw = field.file.read(MAX_CONF_BYTES + 1)
            if len(raw) > MAX_CONF_BYTES:
                raise RcloneError("That file is larger than 1 MB, so it is probably not an rclone.conf.")
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise RcloneError("That file isn't UTF-8 text.")
        elif str(data.get("text", "")).strip():
            text = str(data["text"])
        if not text:
            raise RcloneError("Choose your rclone.conf file (or paste its contents).")
        await m.load_text(text, "upload", str(data.get("password", "")) or None)
        return web.json_response(m.state())

    @_api
    async def rclone_config_unlock(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        data = await req.post()
        await m.unlock(str(data.get("password", "")))
        return web.json_response(m.state())

    @_api
    async def rclone_config_new(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        await m.new_empty()
        return web.json_response(m.state())

    @_api
    async def rclone_config_clear(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        await m.clear()
        return web.json_response(m.state())

    # -------------------------------------------------------------- ops ---- #

    @_api
    async def rclone_op(self, req: web.Request) -> web.Response:
        m = _mgr(req)
        fn = OPS.get(req.match_info["op"])
        if fn is None:
            raise web.HTTPNotFound()
        body = await _body(req)
        return web.json_response(await fn(m, body))

    # ------------------------------------------------------------ files ---- #

    async def rclone_file(self, req: web.Request) -> web.StreamResponse:
        m = _guard(req)
        if block_downloads:
            return web.Response(status=403, text="403: Forbidden")
        try:
            fs = m.check_fs(req.query.get("fs"))
            path = m.check_path(req.query.get("path"), allow_empty=False)
            name = _basename(path)
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            inline = (
                req.query.get("dl") != "1"
                and ((mime.startswith(INLINE_OK) and mime != "image/svg+xml")
                     or mime in ("application/pdf", "text/plain"))
            )
            up = await m.open_object(fs, path, req.headers.get("Range"))
        except RcloneError as e:
            return web.Response(status=e.status, text=e.message)

        headers = {
            "Content-Type": mime,
            "Content-Disposition": _disposition("inline" if inline else "attachment", name),
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=3600",
        }
        if inline and mime != "application/pdf":
            headers["Content-Security-Policy"] = "default-src 'none'; media-src 'self'; img-src 'self'; sandbox"
        for h in ("Content-Length", "Content-Range", "Last-Modified"):
            if up.headers.get(h):
                headers[h] = up.headers[h]
        resp = web.StreamResponse(status=up.status, headers=headers)
        try:
            await resp.prepare(req)
            async for chunk in up.content.iter_chunked(262144):
                await resp.write(chunk)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            log.debug("rclone file: client went away")
            raise
        except Exception:
            log.debug("rclone file: failed part-way", exc_info=True)
        finally:
            up.release()
        return resp

    async def rclone_thumb(self, req: web.Request) -> web.Response:
        m = _guard(req)
        try:
            fs = m.check_fs(req.query.get("fs"))
            path = m.check_path(req.query.get("path"), allow_empty=False)
            await m.ensure_running()
        except RcloneError as e:
            return web.Response(status=e.status)
        data = await m.thumbs.get(fs, path, req.query.get("s", "")[:40], req.query.get("m", "")[:40])
        if not data:
            return web.Response(status=404)
        return web.Response(
            body=data, content_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=604800", "X-Content-Type-Options": "nosniff"},
        )

    async def rclone_upload(self, req: web.Request) -> web.Response:
        m = _guard(req)
        reject_cross_site(req)
        try:
            fs = m.check_fs(req.query.get("fs"))
            directory = m.check_path(req.query.get("dir"))
            if "multipart/form-data" not in req.headers.get("Content-Type", ""):
                raise RcloneError("Invalid upload.")
            await m.upload(fs, directory, req)
        except RcloneError as e:
            return _json_error(e.message, e.status)
        return web.json_response({"ok": True})

    async def rclone_zip(self, req: web.Request) -> web.StreamResponse:
        m = _guard(req)
        reject_cross_site(req)
        if block_downloads:
            return web.Response(status=403, text="403: Forbidden")
        try:
            data = await req.post()
            fs = m.check_fs(data.get("fs"))
            try:
                items = json.loads(str(data.get("items", "[]")))
            except ValueError:
                raise RcloneError("Invalid request.")
            if not isinstance(items, list) or not items:
                raise RcloneError("Nothing selected.")
            files: List[Dict[str, Any]] = []  # {zip, path, mtime}
            for it in items[:MAX_ZIP_FILES]:
                if not isinstance(it, dict):
                    raise RcloneError("Invalid request.")
                p = m.check_path(it.get("p"), allow_empty=False)
                base = _basename(p)
                if it.get("d"):
                    res = await m.rc("operations/list", {
                        "fs": fs, "remote": p,
                        "opt": {"recurse": True, "filesOnly": True, "noMimeType": True}}, timeout=300)
                    for e in res.get("list") or []:
                        rel = str(e.get("Path") or e.get("Name") or "")
                        files.append({"zip": f"{base}/{rel}", "path": f"{p}/{rel}",
                                      "mtime": e.get("ModTime", "")})
                else:
                    files.append({"zip": base, "path": p, "mtime": ""})
                if len(files) > MAX_ZIP_FILES:
                    raise RcloneError(f"Too many files for one ZIP (limit {MAX_ZIP_FILES}).", 413)
            if not files:
                raise RcloneError("Nothing to download (the folders are empty).", 404)
            await m.ensure_running()
        except RcloneError as e:
            return web.Response(status=e.status, text=e.message)

        resp = web.StreamResponse(status=200, headers={
            "Content-Type": "application/zip",
            "Content-Disposition": 'attachment; filename="download.zip"',
            "Cache-Control": "no-store",
        })
        await resp.prepare(req)
        sink = _Sink()
        zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
        used = set()
        try:
            for f in files:
                parts = [s for s in f["zip"].replace("\\", "/").split("/") if s not in ("", ".", "..")]
                name = "/".join(parts) or "file"
                n = 1
                while name in used:
                    n += 1
                    name = f"{n}_{'/'.join(parts)}"
                used.add(name)
                info = zipfile.ZipInfo(name, date_time=_zip_time(f["mtime"]))
                info.compress_type = zipfile.ZIP_STORED
                up = await m.open_object(fs, f["path"])
                try:
                    with zf.open(info, "w", force_zip64=True) as dest:
                        async for chunk in up.content.iter_chunked(262144):
                            dest.write(chunk)
                            if sink.buf:
                                await resp.write(sink.take())
                finally:
                    up.release()
                if sink.buf:
                    await resp.write(sink.take())
            zf.close()
            await resp.write(sink.take())
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            log.debug("rclone zip: client went away")
            raise
        except Exception:
            log.debug("rclone zip: failed part-way", exc_info=True)
        return resp


def _zip_time(mtime: str):
    try:
        dt = datetime.datetime.fromisoformat(mtime.replace("Z", "+00:00"))
        if dt.year >= 1980:
            return dt.timetuple()[:6]
    except ValueError:
        pass
    return time.localtime()[:6]
