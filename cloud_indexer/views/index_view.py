import logging
from datetime import datetime, timedelta, timezone
from typing import List
from urllib.parse import quote

import aiohttp_jinja2
from aiohttp import web
from telethon.tl import types, custom

from cloud_indexer.config import results_per_page, block_downloads
from .base import BaseView
from .entries import build_entry


log = logging.getLogger(__name__)

# Server-side (whole channel) type filters, built into Telegram's search
TYPE_FILTERS = {
    "video": types.InputMessagesFilterVideo,
    "photo": types.InputMessagesFilterPhotos,
    "audio": types.InputMessagesFilterMusic,
    "document": types.InputMessagesFilterDocument,
}


class IndexView(BaseView):
    @aiohttp_jinja2.template("index.html")
    async def index(self, req: web.Request) -> web.Response:
        alias_id = req.match_info["chat"]
        chat = self.chat_ids[alias_id]
        log_msg = ""
        try:
            offset_val = int(req.query.get("page", "1"))
        except Exception:
            offset_val = 1

        log_msg += f"page: {offset_val} | "
        try:
            search_query = req.query.get("search", "")
        except Exception:
            search_query = ""

        type_filter = req.query.get("type", "")
        if type_filter not in TYPE_FILTERS:
            type_filter = ""
        before = req.query.get("before", "")
        offset_date = None
        if before:
            try:
                # offset_date returns messages older than the date, so use the next midnight
                offset_date = datetime.strptime(before, "%Y-%m-%d").replace(
                    tzinfo=timezone.utc
                ) + timedelta(days=1)
            except ValueError:
                before = ""

        log_msg += f"search query: {search_query} | type: {type_filter} | before: {before} | "
        offset_val = 0 if offset_val <= 1 else offset_val - 1
        try:
            kwargs = {
                "entity": chat["chat_id"],
                "limit": results_per_page,
                "add_offset": results_per_page * offset_val,
            }
            if search_query:
                kwargs.update({"search": search_query})
            if type_filter:
                kwargs.update({"filter": TYPE_FILTERS[type_filter]()})
            if offset_date:
                kwargs.update({"offset_date": offset_date})

            messages: List[custom.Message] = (
                await self.client.get_messages(**kwargs)
            ) or []

        except Exception:
            log.debug("failed to get messages", exc_info=True)
            messages = []

        log_msg += f"found {len(messages)} results | "
        log.debug(log_msg)
        results = [e for e in (build_entry(m, alias_id) for m in messages) if e]

        extra = {}
        if search_query:
            extra["search"] = search_query
        if type_filter:
            extra["type"] = type_filter
        if before:
            extra["before"] = before

        prev_page = None
        next_page = None
        if offset_val:
            query = {"page": offset_val, **extra}
            prev_page = {"url": str(req.rel_url.with_query(query)), "no": offset_val}

        if len(messages) == results_per_page:
            query = {"page": offset_val + 2, **extra}
            next_page = {
                "url": str(req.rel_url.with_query(query)),
                "no": offset_val + 2,
            }

        return {
            "item_list": results,
            "prev_page": prev_page,
            "cur_page": offset_val + 1,
            "next_page": next_page,
            "search": search_query,
            "type_filter": type_filter,
            "before": before,
            "name": chat["title"],
            "logo": f"/{alias_id}/logo",
            "title": "Index of " + chat["title"],
            "authenticated": req.app["is_authenticated"],
            "block_downloads": block_downloads,
            "m3u_option": ""
            if not req.app["is_authenticated"]
            else f"{quote(req.app['username'], safe='')}:{quote(req.app['password'], safe='')}@",
        }
