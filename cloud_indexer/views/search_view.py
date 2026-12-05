import asyncio
import logging
from typing import Any, Dict, Optional
from urllib.parse import quote

import aiohttp_jinja2
from aiohttp import web

from cloud_indexer.config import block_downloads
from .base import BaseView
from .entries import build_entry

log = logging.getLogger(__name__)

PER_SOURCE = 12  # results shown per source; "View all" opens the full search there
CONCURRENCY = 3  # sources searched at the same time (keeps Telegram happy)


class SearchView(BaseView):
    @aiohttp_jinja2.template("search.html")
    async def search_all(self, req: web.Request) -> Dict[str, Any]:
        account = req.app["account"]
        if not account.ready:
            raise web.HTTPFound("/telegram")

        query = req.query.get("search", "").strip()[:200]
        sources = req.app["config_store"].active_sources
        groups = []
        searched = len(sources)

        if query:
            sem = asyncio.Semaphore(CONCURRENCY)

            async def one(src) -> Optional[Dict[str, Any]]:
                alias = src["alias"]
                chat = self.chat_ids.get(alias)
                if chat is None:
                    return None
                async with sem:
                    try:
                        msgs = await self.client.get_messages(
                            entity=chat["chat_id"], limit=PER_SOURCE, search=query
                        )
                    except Exception:
                        log.debug(f"search failed in {alias}", exc_info=True)
                        return dict(alias=alias, title=src["title"], results=[], failed=True)
                items = [e for e in (build_entry(m, alias) for m in msgs) if e]
                total = getattr(msgs, "total", None) or len(items)
                return dict(
                    alias=alias,
                    title=src["title"],
                    results=items,
                    total=total,
                    more=total > len(items),
                    failed=False,
                    view_all=f"/{alias}?search={quote(query)}",
                )

            results = await asyncio.gather(*(one(s) for s in sources))
            groups = [g for g in results if g and (g["results"] or g["failed"])]

        return {
            "title": "Search all sources",
            "search": query,
            "groups": groups,
            "searched": searched,
            "authenticated": req.app["is_authenticated"],
            "block_downloads": block_downloads,
            "m3u_option": ""
            if not req.app["is_authenticated"]
            else f"{quote(req.app['username'], safe='')}:{quote(req.app['password'], safe='')}@",
        }
