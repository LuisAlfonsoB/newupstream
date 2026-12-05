from aiohttp import web
import aiohttp_jinja2

from .base import BaseView


class HomeView(BaseView):
    @aiohttp_jinja2.template("home.html")
    async def home(self, req: web.Request) -> web.Response:
        if not req.app["account"].ready:
            return web.HTTPFound("/telegram")  # sign in to Telegram first

        store = req.app["config_store"]
        sources = store.active_sources
        total = len(sources)

        if total == 1 and not req.query.get("all"):
            return web.HTTPFound(f"/{sources[0]['alias']}")

        layout = store.config["layout"]
        cols, rows = layout["columns"], layout["rows"]
        # ?view= switches for this visit; the configured view is the default.
        view = req.query.get("view")
        if view not in ("grid", "list"):
            view = layout["view"]

        # "rows" is rows per page: rows x columns sources, then paginate.
        per_page = cols * rows if rows else 0
        pages = -(-total // per_page) if per_page else 1
        pages = max(pages, 1)
        try:
            page = int(req.query.get("page", "1"))
        except ValueError:
            page = 1
        page = min(max(page, 1), pages)
        if per_page:
            sources = sources[(page - 1) * per_page : page * per_page]

        return {
            "chats": [
                {
                    "page_id": s["alias"],
                    "name": s["title"],
                    "url": f"/{s['alias']}",
                }
                for s in sources
            ],
            "authenticated": req.app["is_authenticated"],
            "heading": layout["title"],
            "show_logos": layout["show_logos"],
            "view": view,
            # Columns shown at each screen width; never more than `cols`.
            "grid": {
                "base": min(cols, 2),
                "sm": min(cols, 4),
                "md": min(cols, 5),
                "lg": cols,
            },
            "cur_page": page,
            "prev_page": page - 1 if page > 1 else None,
            "next_page": page + 1 if page < pages else None,
            "no_sources": total == 0,
            "addable": [
                {"alias": r["alias"], "title": r["title"]} for r in store.addable()
            ],
            "show_setup": not store.customized,
        }
