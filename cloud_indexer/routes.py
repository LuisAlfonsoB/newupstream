import logging
from typing import List

from aiohttp import web
from aiohttp.web_routedef import RouteDef

from .views import Views

log = logging.getLogger(__name__)

# One generic set of routes for every chat. Which aliases actually exist is decided
# at request time from the catalog (see views.middlewhere), so chats can appear or
# disappear after sign-in, a refresh or a settings change without restarting.
ALIAS = r"[A-Za-z0-9_=-]+"


def get_common_routes(handler: Views) -> List[RouteDef]:
    p = "/{chat:" + ALIAS + "}"
    return [
        web.get(p, handler.index, name="index"),
        web.get(p + r"/logo", handler.logo, name="logo"),
        web.get(p + r"/{id:\d+}/view", handler.info, name="info"),
        web.get(p + r"/{id:\d+}/thumbnail", handler.thumbnail_get, name="thumbnail_get"),
        web.get(p + "/zip", handler.zip_get, name="zip_get"),
        web.get(p + r"/{id:\d+}/subtitle.vtt", handler.subtitle_get, name="subtitle_get"),
        # Route names containing "download_" get the HTTP basic-auth check (middleware).
        web.get(p + r"/{id:\d+}/{filename}", handler.download_get, name="download_get"),
        web.head(p + r"/{id:\d+}/{filename}", handler.download_head, name="download_head"),
    ]


def setup_routes(app: web.Application, handler: Views) -> None:
    routes = [
        web.get("/", handler.home, name="home"),
        web.get("/login", handler.login_get, name="login_page"),
        web.post("/login", handler.login_post, name="login_handle"),
        web.get("/logout", handler.logout_get, name="logout"),
        web.get("/favicon.ico", handler.faviconicon, name="favicon"),
        web.get("/search", handler.search_all, name="search_all"),
        web.get("/settings", handler.settings_get, name="settings_page"),
        web.post("/settings/gist", handler.settings_gist, name="settings_gist"),
        web.post("/settings/save", handler.settings_save, name="settings_save"),
        web.post("/settings/reset", handler.settings_reset, name="settings_reset"),
        web.post("/settings/reorder", handler.settings_reorder, name="settings_reorder"),
        web.post("/settings/add", handler.settings_add, name="settings_add"),
        web.post("/settings/remove", handler.settings_remove, name="settings_remove"),
        web.get("/telegram", handler.telegram_get, name="telegram_page"),
        web.post("/telegram/phone", handler.telegram_phone, name="telegram_phone"),
        web.post("/telegram/code", handler.telegram_code, name="telegram_code"),
        web.post("/telegram/password", handler.telegram_password, name="telegram_password"),
        web.post("/telegram/restart", handler.telegram_restart, name="telegram_restart"),
        web.post("/telegram/signout", handler.telegram_signout, name="telegram_signout"),
        web.post("/telegram/refresh", handler.telegram_refresh, name="telegram_refresh"),
        # --- rclone tab (all of these need the site login; see views/rclone_view.py)
        web.get("/rclone", handler.rclone_get, name="rclone_page"),
        web.get("/rclone/api/state", handler.rclone_state, name="rclone_state"),
        web.post("/rclone/api/config/gist", handler.rclone_config_gist, name="rclone_config_gist"),
        web.post("/rclone/api/config/refetch", handler.rclone_config_refetch, name="rclone_config_refetch"),
        web.post("/rclone/api/config/upload", handler.rclone_config_upload, name="rclone_config_upload"),
        web.post("/rclone/api/config/unlock", handler.rclone_config_unlock, name="rclone_config_unlock"),
        web.post("/rclone/api/config/new", handler.rclone_config_new, name="rclone_config_new"),
        web.post("/rclone/api/config/clear", handler.rclone_config_clear, name="rclone_config_clear"),
        web.post("/rclone/api/op/{op}", handler.rclone_op, name="rclone_op"),
        web.get("/rclone/file", handler.rclone_file, name="rclone_file"),
        web.get("/rclone/thumb", handler.rclone_thumb, name="rclone_thumb"),
        web.post("/rclone/upload", handler.rclone_upload, name="rclone_upload"),
        web.post("/rclone/zip", handler.rclone_zip, name="rclone_zip"),
        # --- restream tab (needs the site login too)
        web.get("/restream", handler.restream_get, name="restream_page"),
        web.get("/restream/api/list", handler.restream_list, name="restream_list"),
        web.post("/restream/api/start", handler.restream_start, name="restream_start"),
        web.post("/restream/api/stop", handler.restream_stop, name="restream_stop"),
        web.post("/restream/api/clear", handler.restream_clear, name="restream_clear"),
        web.get("/restream/browser/ws", handler.restream_browser_ws, name="restream_browser_ws"),
        web.post("/restream/api/browser/close", handler.restream_browser_close, name="restream_browser_close"),
        web.post("/restream/api/browser/reset", handler.restream_browser_reset, name="restream_browser_reset"),
        web.post("/restream/api/cookies/save", handler.restream_cookies_save, name="restream_cookies_save"),
        web.post("/restream/api/cookies/clear", handler.restream_cookies_clear, name="restream_cookies_clear"),
    ]
    # Fixed routes first, then the generic per-chat ones, then the catch-all.
    routes.extend(get_common_routes(handler))
    routes.append(web.view(r"/{wildcard:.*}", handler.wildcard, name="wildcard"))
    app.add_routes(routes)
