"""The Restream tab: pull a stream/video URL and push it, unchanged, into an RTMP server."""
import asyncio
import json
import logging
from urllib.parse import urlsplit
from typing import Any, Dict

import aiohttp_jinja2
from aiohttp import web

from ..rclone_manager import RcloneError
from ..browser import BrowserError
from ..restream import RestreamManager, RestreamError
from ..restream_cookies import parse_cookies
from .base import BaseView
from .guards import reject_cross_site

log = logging.getLogger(__name__)


def _mgr(req: web.Request) -> RestreamManager:
    # Starting streams uses server bandwidth and the keys of your accounts, so, like the
    # rclone tab, it only works when the site itself is password protected.
    if not req.app["is_authenticated"]:
        raise web.HTTPForbidden(text="Set TGINDEX_USERNAME and PASSWORD to enable the restream tab.")
    return req.app["restream"]


def _api(fn):
    async def wrapper(self, req: web.Request) -> web.StreamResponse:
        m = _mgr(req)
        if req.method != "GET":
            reject_cross_site(req)
        try:
            return await fn(self, req, m)
        except RcloneError as e:  # RestreamError is a subclass
            return web.json_response({"error": e.message}, status=e.status)
        except web.HTTPException:
            raise
        except Exception:
            log.exception("restream endpoint failed")
            return web.json_response({"error": "Something went wrong on the server."}, status=500)

    wrapper.__name__ = fn.__name__
    return wrapper


async def _json(req: web.Request) -> Dict[str, Any]:
    try:
        data = await req.json()
    except (ValueError, UnicodeDecodeError):
        raise RcloneError("Invalid request.")
    if not isinstance(data, dict):
        raise RcloneError("Invalid request.")
    return data


class RestreamView(BaseView):
    @aiohttp_jinja2.template("restream.html")
    async def restream_get(self, req: web.Request) -> Dict[str, Any]:
        return {
            "title": "Restream",
            "active_tab": "restream",
            "authenticated": req.app["is_authenticated"],
            "enabled": req.app["is_authenticated"],
        }

    @_api
    async def restream_list(self, req: web.Request, m: RestreamManager) -> web.Response:
        return web.json_response(m.listing())

    @_api
    async def restream_start(self, req: web.Request, m: RestreamManager) -> web.Response:
        task = await m.start(await _json(req))
        return web.json_response({"id": task.id})

    @_api
    async def restream_stop(self, req: web.Request, m: RestreamManager) -> web.Response:
        await m.stop(str((await _json(req)).get("id", "")))
        return web.json_response({"ok": True})

    @_api
    async def restream_clear(self, req: web.Request, m: RestreamManager) -> web.Response:
        m.clear_finished()
        return web.json_response({"ok": True})

    @_api
    async def restream_cookies_save(self, req: web.Request, m: RestreamManager) -> web.Response:
        if m.cookies is None:
            raise RestreamError("Cookies aren't available on this server.", 500)
        n = m.cookies.add(parse_cookies((await _json(req)).get("text")))
        return web.json_response({"saved": n})

    @_api
    async def restream_cookies_clear(self, req: web.Request, m: RestreamManager) -> web.Response:
        if m.cookies is not None:
            m.cookies.clear(str((await _json(req)).get("domain") or ""))
        return web.json_response({"ok": True})

    async def restream_browser_ws(self, req: web.Request) -> web.StreamResponse:
        """Screencast out, mouse/keyboard in. Same login as the rest of the tab."""
        m = _mgr(req)
        origin = req.headers.get("Origin")
        if origin and urlsplit(origin).netloc != req.host:  # no cross-site WebSocket hijacking
            raise web.HTTPForbidden(text="Cross-site requests are not allowed.")
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=256 * 1024)
        await ws.prepare(req)
        if m.browser is None:
            await ws.send_json({"t": "error", "error": "The browser isn't available on this server."})
            await ws.close()
            return ws
        await ws.send_json({"t": "status", "msg": "Starting the browser…"})
        try:
            sess = await m.browser.open()
        except BrowserError as e:
            await ws.send_json({"t": "error", "error": e.message})
            await ws.close()
            return ws
        q = sess.subscribe()

        async def pump() -> None:
            while True:
                kind, payload = await q.get()
                if kind == "frame":
                    await ws.send_bytes(payload)
                else:
                    await ws.send_json(payload)

        sender = asyncio.ensure_future(pump())
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    try:
                        await sess.handle(json.loads(msg.data))
                    except ValueError:
                        pass
                elif msg.type in (web.WSMsgType.ERROR, web.WSMsgType.CLOSE):
                    break
        finally:
            sender.cancel()
            sess.unsubscribe(q)
        return ws

    @_api
    async def restream_browser_close(self, req: web.Request, m: RestreamManager) -> web.Response:
        if m.browser is not None:
            await m.browser.close()
        return web.json_response({"ok": True})

    @_api
    async def restream_browser_reset(self, req: web.Request, m: RestreamManager) -> web.Response:
        """Close the browser and forget every login stored in its profile."""
        if m.browser is not None:
            await m.browser.reset_profile()
        return web.json_response({"ok": True})
