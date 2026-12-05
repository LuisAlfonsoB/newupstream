import asyncio
import pathlib
import logging

import aiohttp_jinja2
import jinja2
from markupsafe import Markup
from aiohttp import web
from aiohttp_session import session_middleware
from aiohttp_session.cookie_storage import EncryptedCookieStorage

from .routes import setup_routes
from .account import TelegramAccount
from .discovery import discover_sources
from .views import Views, middleware_factory
from .user_config import ConfigStore
from .rclone_manager import RcloneManager
from .rclone_thumbs import ThumbnailService
from .restream import RestreamManager
from .browser import BrowserConfig, BrowserService
from .restream import _check_host
from .pinger import Pinger, parse_urls
from .restream_cookies import CookieStore
from .torrent_stream import TorrentConfig, TorrentService
from .config import (
    host,
    port,
    session_string,
    session_file,
    api_id,
    api_hash,
    authenticated,
    username,
    password,
    SESSION_COOKIE_LIFETIME,
    SECRET_KEY,
    config_file,
    gist_url,
    github_token,
    rclone_config_file,
    rclone_gist_url,
    rclone_bin,
    rclone_allow_local,
    rclone_thumb_cache_mb,
    rclone_thumbnails,
    rclone_thumb_max_image_mb,
    ffmpeg_bin,
    restream_max,
    ping_url,
    ping_interval,
    restream_allow_private,
    restream_cookies_file,
    browser_profile_dir,
    browser_idle_min,
    browser_width,
    browser_height,
    browser_quality,
    browser_lite,
    torrent_dir,
    torrent_ahead_mb,
    torrent_behind_mb,
    torrent_pin_mb,
    torrent_max_up_kb,
    torrent_port,
    torrent_min_free_mb,
    torrent_seed_up_kb,
)


log = logging.getLogger(__name__)


class Indexer:

    TEMPLATES_ROOT = pathlib.Path(__file__).parent / "templates"

    def __init__(self):
        middlewares = []
        if authenticated:
            middlewares.append(
                session_middleware(
                    EncryptedCookieStorage(
                        secret_key=SECRET_KEY.encode(),
                        max_age=60 * SESSION_COOKIE_LIFETIME,
                        cookie_name="TG_INDEX_SESSION",
                        secure=True,
                        samesite="Lax",
                    )
                )
            )

        middlewares.append(middleware_factory())
        self.loop = asyncio.get_event_loop()

        self.server = web.Application(middlewares=middlewares)

        self.server.on_startup.append(self.startup)
        self.server.on_cleanup.append(self.cleanup)

        # The Telegram client is created in startup(): it may begin signed out, and the
        # user then signs in from the /telegram page.
        self.views = Views(None)
        self.account = TelegramAccount(
            api_id,
            api_hash,
            env_session=session_string,
            session_file=session_file,
            on_ready=self._account_ready,
            on_lost=self._account_lost,
        )
        self.config_store = ConfigStore(
            config_file,
            github_token=github_token or None,
            initial_gist=gist_url or None,
        )
        self.server["config_store"] = self.config_store
        self.rclone = RcloneManager(
            rclone_config_file,
            github_token=github_token or None,
            initial_gist=rclone_gist_url or None,
            rclone_bin=rclone_bin or None,
            allow_local=rclone_allow_local,
        )
        self.rclone.thumbs = ThumbnailService(
            self.rclone,
            cache_mb=rclone_thumb_cache_mb,
            max_image_mb=rclone_thumb_max_image_mb,
            enabled=rclone_thumbnails,
        )
        self.server["rclone"] = self.rclone
        self.restream = RestreamManager(
            self.rclone,
            ffmpeg=ffmpeg_bin or None,
            max_streams=restream_max,
            allow_private=restream_allow_private,
            cookies=CookieStore(restream_cookies_file),
            browser=BrowserService(
                BrowserConfig(profile_dir=browser_profile_dir, width=browser_width, height=browser_height,
                              idle_minutes=browser_idle_min, quality=browser_quality, lite=browser_lite),
                host_check=lambda host: _check_host(host, restream_allow_private)),
            torrents=TorrentService(TorrentConfig(
                directory=torrent_dir, ahead_mb=torrent_ahead_mb, behind_mb=torrent_behind_mb,
                pin_mb=torrent_pin_mb, max_up_kb=torrent_max_up_kb, port=torrent_port,
                min_free_mb=torrent_min_free_mb, seed_up_kb=torrent_seed_up_kb)),
        )
        self.server["restream"] = self.restream
        self.pinger = Pinger(parse_urls(ping_url), ping_interval)
        self.restream.torrents.cleanup_stale()  # a crashed run may have left a partial download
        self.server["account"] = self.account

        self.server["is_authenticated"] = authenticated
        self.server["username"] = username
        self.server["password"] = password

        setup_routes(self.server, self.views)

    async def _account_ready(self, client) -> None:
        """Signed in (at startup or from the web): list the chats and apply the config."""
        self.views.client = client
        count = await discover_sources(self.views)
        log.info("Found %s chat(s) to offer", count)
        self.config_store.refresh()

    async def _account_lost(self) -> None:
        self.views.client = None
        self.views.chat_ids.clear()
        self.config_store.refresh()

    async def startup(self, server: web.Application):
        # Saved layout/sources first (or GIST_URL when nothing is saved)...
        await self.config_store.startup(self.views.chat_ids)
        # ...then connect. Signed out is fine: the home page sends you to /telegram.
        await self.account.start()
        log.debug("telegram client started! signed in: %s", self.account.ready)
        # rclone starts from the saved rclone.conf (or RCLONE_GIST_URL); with none it
        # simply waits for you to load one on the /rclone page.
        await self.rclone.startup()

        loader = jinja2.FileSystemLoader(str(self.TEMPLATES_ROOT))
        aiohttp_jinja2.setup(server, loader=loader)
        self.pinger.start()  # no-op unless PING_URL is set

    async def cleanup(self, server: web.Application):
        await self.pinger.stop()
        await self.restream.stop_all()
        if self.restream.browser:
            await self.restream.browser.close()
        if self.restream.torrents:
            await self.restream.torrents.shutdown()
        await self.rclone.shutdown()
        await self.account.close()
        log.debug("telegram client disconnected!")

    def run(self):
        web.run_app(self.server, host=host, port=port, loop=self.loop)
