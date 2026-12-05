import logging
from typing import Any, Dict, Optional

import aiohttp_jinja2
from aiohttp import web

from ..account import AccountError, CODE_SENT, PASSWORD, READY, SIGNED_OUT, TelegramAccount
from ..discovery import discover_sources
from .base import BaseView
from .guards import reject_cross_site, require_app_login

log = logging.getLogger(__name__)


def _account(req: web.Request) -> TelegramAccount:
    return req.app["account"]


def _page(
    req: web.Request, message: Optional[str] = None, kind: str = "ok"
) -> Dict[str, Any]:
    acc = _account(req)
    return {
        "title": "Telegram account",
        "authenticated": req.app["is_authenticated"],
        "enabled": req.app["is_authenticated"],
        "stage": acc.stage,
        "label": acc.label,
        "source": acc.source,
        "can_sign_out": acc.ready and acc.source != "env",
        "phone": acc.masked_phone,
        "notice": acc.notice,
        "persist_error": acc.persist_error,
        "message": message,
        "message_kind": kind,
        "STAGES": {"out": SIGNED_OUT, "code": CODE_SENT, "password": PASSWORD, "ready": READY},
    }


class TelegramView(BaseView):
    @aiohttp_jinja2.template("telegram.html")
    async def telegram_get(self, req: web.Request) -> Dict[str, Any]:
        return _page(req)

    @aiohttp_jinja2.template("telegram.html")
    async def telegram_phone(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        require_app_login(req)
        data = await req.post()
        try:
            await _account(req).send_code(str(data.get("phone", "")))
        except AccountError as e:
            return _page(req, str(e), "error")
        return _page(req, "Code sent. Check your Telegram app (or SMS).")

    @aiohttp_jinja2.template("telegram.html")
    async def telegram_code(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        require_app_login(req)
        acc = _account(req)
        data = await req.post()
        try:
            await acc.submit_code(str(data.get("code", "")))
        except AccountError as e:
            return _page(req, str(e), "error")
        if acc.ready:
            return web.HTTPFound("/settings?welcome=1")
        return _page(req, "This account has two-step verification. Enter your password.")

    @aiohttp_jinja2.template("telegram.html")
    async def telegram_password(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        require_app_login(req)
        acc = _account(req)
        data = await req.post()
        try:
            await acc.submit_password(str(data.get("password", "")))
        except AccountError as e:
            return _page(req, str(e), "error")
        return web.HTTPFound("/settings?welcome=1")

    @aiohttp_jinja2.template("telegram.html")
    async def telegram_restart(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        require_app_login(req)
        await _account(req).restart()
        return _page(req)

    @aiohttp_jinja2.template("telegram.html")
    async def telegram_signout(self, req: web.Request) -> Dict[str, Any]:
        reject_cross_site(req)
        require_app_login(req)
        try:
            await _account(req).sign_out()
        except AccountError as e:
            return _page(req, str(e), "error")
        return _page(req, "Signed out.")

    async def telegram_refresh(self, req: web.Request) -> web.Response:
        """Re-read the account's chats (e.g. after joining a new channel)."""
        reject_cross_site(req)
        require_app_login(req)
        acc = _account(req)
        if not acc.ready:
            return web.HTTPFound("/telegram")
        try:
            await discover_sources(self)
        except Exception:
            log.exception("Refreshing chats failed")
            return web.HTTPFound("/settings?refresh=failed")
        req.app["config_store"].refresh()
        return web.HTTPFound("/settings?refresh=ok")
