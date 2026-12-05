import logging
from typing import Any, Dict, List, Optional

import aiohttp_jinja2
from aiohttp import web

from ..user_config import ConfigError, ConfigStore, GistError
from .base import BaseView
from .guards import reject_cross_site

log = logging.getLogger(__name__)


def _store(req: web.Request) -> ConfigStore:
    return req.app["config_store"]


def _warnings(missing: List[str]) -> List[str]:
    if not missing:
        return []
    shown = ", ".join(missing[:10]) + (" …" if len(missing) > 10 else "")
    return [
        f"{len(missing)} source(s) in the config were ignored because they are not "
        f"available in this index (not in your account, or excluded by "
        f"INDEX_SETTINGS): {shown}"
    ]


def _page(
    req: web.Request,
    message: Optional[str] = None,
    kind: str = "ok",
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    store = _store(req)
    return {
        "title": "Settings",
        "authenticated": req.app["is_authenticated"],
        "rows": store.editor_rows(),
        "layout": store.config["layout"],
        "gist_url": store.meta.get("gist_url", ""),
        "gist_file": store.meta.get("gist_file", ""),
        "origin": store.meta.get("origin"),
        "customized": store.customized,
        "json_text": store.export_json(),
        "message": message,
        "message_kind": kind,
        "warnings": warnings or [],
        "persist_error": store.persist_error,
        "account": req.app["account"].summary(),
        "can_manage_account": req.app["is_authenticated"],
    }


class SettingsView(BaseView):
    @aiohttp_jinja2.template("settings.html")
    async def settings_get(self, req: web.Request) -> Dict[str, Any]:
        account = req.app["account"]
        # Fixed texts keyed by a flag, so nothing from the URL is ever shown.
        if req.query.get("welcome") and account.ready:
            return _page(
                req,
                f"Signed in as {account.label}. Choose the chats to index below, "
                "put them in the order you like, then Save.",
            )
        if req.query.get("refresh") == "ok":
            return _page(req, "Chat list refreshed.")
        if req.query.get("refresh") == "failed":
            return _page(req, "Telegram didn't return your chats. Try again in a moment.", "error")
        return _page(req)

    @aiohttp_jinja2.template("settings.html")
    async def settings_gist(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        store = _store(req)
        data = await req.post()
        link = str(data.get("gist", "")).strip()
        try:
            missing = await store.load_from_gist(link)
        except GistError as e:
            return _page(req, str(e), "error")
        message = (
            f"Loaded {store.meta.get('gist_file')} from the gist: "
            f"{len(store.active_sources)} source(s) active."
        )
        return _page(req, message, "ok", _warnings(missing))

    @aiohttp_jinja2.template("settings.html")
    async def settings_save(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        store = _store(req)
        data = await req.post()

        # Rows are posted in the order they appear on screen (that's the order
        # the user arranged). Unticked checkboxes are simply absent from a POST.
        sources = []
        for alias in data.getall("src", []):
            chat = store.catalog.get(str(alias))
            if chat is None or f"en_{alias}" not in data:
                continue
            item: Dict[str, Any] = {"id": chat["chat_id"]}
            custom = str(data.get(f"title_{alias}", "")).strip()
            if custom:
                item["title"] = custom
            sources.append(item)

        raw = {
            "layout": {
                "columns": data.get("columns"),
                "rows": data.get("rows"),
                "title": str(data.get("title", "")),
                "show_logos": "show_logos" in data,
                **({"view": str(data.get("view"))} if "view" in data else {}),
            },
            "sources": sources,
        }
        try:
            store.set_config(raw, "manual")
        except ConfigError as e:
            return _page(req, str(e), "error")
        return _page(req, f"Saved. {len(store.active_sources)} source(s) active.")

    async def settings_reorder(self, req: web.Request) -> web.Response:
        """Save a new order dragged together on the home page. Body: {"order": [alias, ...]}"""
        reject_cross_site(req)
        try:
            body = await req.json()
            order = body["order"]
            if not isinstance(order, list) or not all(isinstance(a, str) for a in order):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return web.json_response({"ok": False, "error": "Bad request."}, status=400)
        try:
            _store(req).reorder(order)
        except ConfigError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True, "saved": _store(req).persist_error is None})

    async def _alias_action(self, req: web.Request, action: str) -> web.Response:
        reject_cross_site(req)
        try:
            body = await req.json()
            alias = body["alias"]
            if not isinstance(alias, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return web.json_response({"ok": False, "error": "Bad request."}, status=400)
        store = _store(req)
        try:
            title = store.add(alias) if action == "add" else store.remove(alias)
        except ConfigError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response(
            {"ok": True, "title": title, "saved": store.persist_error is None}
        )

    async def settings_add(self, req: web.Request) -> web.Response:
        return await self._alias_action(req, "add")

    async def settings_remove(self, req: web.Request) -> web.Response:
        return await self._alias_action(req, "remove")

    @aiohttp_jinja2.template("settings.html")
    async def settings_reset(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        _store(req).reset()
        return _page(req, "Back to defaults: every allowed source is shown.")
