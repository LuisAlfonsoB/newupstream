"""Finds the chats the account can see and registers them in the catalog.

INDEX_SETTINGS decides which chats are *allowed*; the Settings page then lets the
user pick, order and rename among them. Called after sign-in and on "Refresh chats".
"""
import logging
from typing import Dict

from telethon.tl.types import Channel, Chat, User

from .config import index_settings

log = logging.getLogger(__name__)


async def discover_sources(handler) -> int:
    """Rebuild ``handler.chat_ids`` from Telegram. Returns how many chats were found.

    The catalog is built on the side and swapped in without any await in between,
    so requests never see a half-filled list. It is updated *in place* because the
    config store holds a reference to the same dict.
    """
    client = handler.client
    found: Dict[str, Dict] = {}

    index_all = index_settings["index_all"]
    exclude_chats = index_settings["exclude_chats"]
    include_chats = index_settings["include_chats"]

    if index_all:
        async for chat in client.iter_dialogs():
            if chat.id in exclude_chats:
                continue
            entity = chat.entity
            if isinstance(entity, User) and not index_settings["index_private"]:
                log.debug(f"{chat.title}, private: skipped")
                continue
            elif isinstance(entity, Channel) and not index_settings["index_channel"]:
                log.debug(f"{chat.title}, channel: skipped")
                continue
            elif isinstance(entity, Chat) and not index_settings["index_group"]:
                log.debug(f"{chat.title}, group: skipped")
                continue
            alias_id = handler.generate_alias_id(chat, found)
            log.debug(f"Index added for {chat.id} at /{alias_id}")
    else:
        for chat_id in include_chats:
            try:
                chat = await client.get_entity(chat_id)
            except Exception as e:
                log.warning("Could not load chat %s from include_chats: %s", chat_id, e)
                continue
            alias_id = handler.generate_alias_id(chat, found)
            log.debug(f"Index added for {chat.id} at /{alias_id}")

    handler.chat_ids.clear()
    handler.chat_ids.update(found)
    return len(found)
