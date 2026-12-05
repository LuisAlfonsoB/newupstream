import base64
import hashlib
from typing import Dict, Optional, Union

from telethon.tl.types import Chat, User, Channel

from ..config import SHORT_URL_LEN
from ..telegram import Client
from .home_view import HomeView
from .wildcard_view import WildcardView
from .download import Download
from .index_view import IndexView
from .info_view import InfoView
from .logo_view import LogoView
from .thumbnail_view import ThumbnailView
from .login_view import LoginView
from .logout_view import LogoutView
from .faviconicon_view import FaviconIconView
from .settings_view import SettingsView
from .telegram_view import TelegramView
from .rclone_view import RcloneView
from .restream_view import RestreamView
from .search_view import SearchView
from .zip_view import ZipView
from .subtitle_view import SubtitleView
from .middlewhere import middleware_factory


TELEGRAM_CHAT = Union[Chat, User, Channel]


class Views(
    HomeView,
    Download,
    IndexView,
    InfoView,
    LogoView,
    ThumbnailView,
    WildcardView,
    LoginView,
    LogoutView,
    FaviconIconView,
    SettingsView,
    TelegramView,
    RcloneView,
    RestreamView,
    SearchView,
    ZipView,
    SubtitleView,
):
    def __init__(self, client: Optional[Client] = None):
        self.client = client
        self.url_len = SHORT_URL_LEN
        self.chat_ids: Dict[str, Dict[str, str]] = {}

    def generate_alias_id(
        self, chat: TELEGRAM_CHAT, registry: Optional[Dict[str, Dict[str, str]]] = None
    ) -> str:
        """Pick a short unique alias for the chat and record it in `registry`
        (defaults to the live catalog)."""
        if registry is None:
            registry = self.chat_ids
        chat_id = chat.id
        title = chat.title

        while True:
            orig_id = f"{chat_id}"  # the original id
            unique_hash = hashlib.md5(orig_id.encode()).digest()
            alias_id = base64.b64encode(unique_hash, b"__").decode()[: self.url_len]

            if alias_id in registry:
                self.url_len += (
                    1  # increment url_len just incase the hash is already used.
                )
                continue
            elif (
                self.url_len > SHORT_URL_LEN
            ):  # reset url_len to initial if hash was unique.
                self.url_len = SHORT_URL_LEN

            registry[alias_id] = {
                "chat_id": chat_id,
                "alias_id": alias_id,
                "title": title,
            }

            return alias_id
